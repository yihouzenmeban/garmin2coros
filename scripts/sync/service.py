from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import sys
import threading

from worker_config import WorkerSettings, load_worker_settings
from garmin.factory import create_garmin_client
from garmin.backend import GarminApiError
from .repository import SyncRepository
from garmin.garth_auth import GarthOAuthConsumerError
from coros.coros_client import CorosActivityUploadError, CorosClient
from coros.importer import CorosImporter
from oss.factory import create_storage_client
from oss.sts_token_error import StsTokenError
from utils.sync_progress import FailureSummary, SyncProgress
from utils.activity_scan import ScanState
from utils.sync_timing import StageTimings
from utils.sync_errors import GARMIN_AUTH_EXIT_CODE, error_chain, is_garmin_auth_error, network_error_detail
from .transfer import ActivityTransfer, ArchiveCache, TransferResult


def error_detail(error: Exception) -> str:
    if isinstance(error, (CorosActivityUploadError, StsTokenError, GarthOAuthConsumerError, GarminApiError)):
        return str(error)
    return network_error_detail(error)


def report_failure(stage: str, error: Exception) -> None:
    print(f"{stage}失败：{error_detail(error)}", file=sys.stderr, flush=True)


def main(module_load_seconds: float = 0.0, *, settings: WorkerSettings | None = None) -> int:
    print(f"[sync] 模块加载耗时：{module_load_seconds:.2f}s", flush=True)
    timings = StageTimings()
    garmin_db = None
    garmin_client = None
    importer = None
    coros_client = None
    stage = "初始化同步"
    try:
        settings = settings or load_worker_settings()
        garmin_db = SyncRepository(settings.paths.database)
        garmin_db.initialize(keep_open=True)
        cache = ArchiveCache(settings.paths.fit_dir)
        garmin_client = create_garmin_client(settings.garmin, token_path=settings.paths.token_file)

        stage = "Garmin 登录"
        with timings.measure(stage):
            garmin_client.ensure_login()
        stage = "获取 Garmin 运动"
        scan = ScanState(settings.paths.state_dir / "garmin-scan.json")
        requested = settings.options.full_scan
        full_scan = requested or (not settings.garmin.newest_num and scan.should_full_scan(garmin_db.has_activities()))
        scan_mode = "完整扫描" if full_scan else "增量扫描"
        if not full_scan and settings.garmin.newest_num:
            scan_mode = f"限量增量扫描（最多 {settings.garmin.newest_num} 条）"
        print(f"扫描模式：{scan_mode}", flush=True)
        known_tail: set[int] = set()

        def is_known_page(page: list[int]) -> bool:
            known = garmin_db.known_ids(page)
            complete = known.issuperset(page)
            # Keep just the last mixed page and the two known pages that stop the scan.
            if not complete:
                known_tail.clear()
            known_tail.update(known)
            return complete

        with timings.measure(stage):
            activity_ids = garmin_client.get_activity_ids(full_scan=full_scan, is_known_page=is_known_page)
        if not isinstance(activity_ids, list):
            raise ValueError("Invalid Garmin activity list.")
        print(f"获取 Garmin 运动：{len(activity_ids)} 条", flush=True)

        stage = "读取同步状态"
        with timings.measure(stage):
            if known_tail:
                garmin_db.save_activities(value for value in activity_ids if value not in known_tail)
            else:
                garmin_db.save_activities(activity_ids)
            del activity_ids
            if full_scan:
                scan.mark_complete()
            pending_ids = garmin_db.pending_ids()
        print(f"待同步：{len(pending_ids)} 条（包含此前失败记录）", flush=True)
        remaining = garmin_db.queue_size() - len(pending_ids)
        if remaining:
            print(f"本批未包含：{remaining} 条（等待后续批次或重试时间）", flush=True)
        progress = SyncProgress(len(pending_ids))
        failures = FailureSummary()
        if not pending_ids:
            print("同步结果：成功 0 条，失败 0 条", flush=True)
            return 0

        stage = "登录 COROS"
        coros_client = CorosClient(
            settings.coros.email, settings.coros.password
        )
        with timings.measure(stage):
            coros_client.login()

        max_workers = settings.options.upload_workers
        download_slots = threading.BoundedSemaphore(settings.options.download_workers)
        futures = {}
        needs_auth = False
        persistence_error = None

        def finish_activity(activity_id, failed_stage, error, *, successes_committed):
            nonlocal stage, needs_auth, persistence_error
            if failed_stage == "下载" and error is not None and is_garmin_auth_error(error):
                needs_auth = True
            if error is None:
                stage = "更新同步状态"
                try:
                    if not successes_committed:
                        garmin_db.mark_synced(activity_id)
                    try:
                        cache.remove(activity_id)
                    except OSError:
                        print("下载缓存清理失败，已保留本地文件。", file=sys.stderr)
                except Exception as update_error:
                    failed_stage, error = stage, update_error
            if error is not None:
                stage = "记录同步失败"
                immediate = failed_stage == "下载" and is_garmin_auth_error(error)
                try:
                    garmin_db.mark_failed(activity_id, immediate=immediate)
                except Exception as write_error:
                    # Stop scheduling, but persist other imports already accepted by COROS.
                    if persistence_error is None:
                        persistence_error = write_error
                    return
                failures.add(failed_stage, error_detail(error))
            progress.advance(error is None)

        def consume_result(activity_id: int, result: TransferResult, *, successes_committed: bool = False) -> None:
            finish_activity(activity_id, result.stage, result.error, successes_committed=successes_committed)
            if result.error is not None:
                # Worker frames can point back to the Future holding this result and its response body.
                for cause in error_chain(result.error):
                    cause.with_traceback(None)

        def drain_uploads(block=False):
            if not futures:
                return
            done, _ = wait(futures, timeout=None if block else 0, return_when=FIRST_COMPLETED)
            if not done:
                return
            results = [(futures.pop(future), future.result()) for future in done]
            successes = [activity_id for activity_id, result in results if result.error is None]
            committed = False
            if len(successes) > 1:
                try:
                    garmin_db.mark_synced_many(successes)
                    committed = True
                except Exception:
                    # Retry the idempotent updates individually to isolate a failing row.
                    pass
            for activity_id, result in results:
                consume_result(activity_id, result, successes_committed=committed)

        stage = "准备上传"
        try:
            with timings.measure(stage):
                storage_client = create_storage_client(coros_client)
                importer = CorosImporter(coros_client, storage_client, timings)
        except Exception as error:
            stage = "记录同步失败"
            garmin_db.mark_failed_many(pending_ids)
            detail = error_detail(error)
            for _ in pending_ids:
                failures.add("准备上传", detail)
                progress.advance(False)
            failures.write()
            print(f"同步结果：成功 0 条，失败 {progress.failed} 条", flush=True)
            return 1

        stage = "准备下载会话"
        with timings.measure(stage):
            garmin_client.prepare_downloads()

        transfer = ActivityTransfer(garmin_client, importer, cache, download_slots, timings)

        if len(pending_ids) == 1 or max_workers == 1:
            # Serial transfers can reuse the scanning thread's Personal API session.
            for activity_id in pending_ids:
                consume_result(activity_id, transfer.run(activity_id))
                if persistence_error is not None:
                    break
        else:
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                for activity_id in pending_ids:
                    if len(futures) >= max_workers:
                        drain_uploads(block=True)
                    if persistence_error is not None:
                        break
                    futures[pool.submit(transfer.run, activity_id)] = activity_id
                    drain_uploads()
                while futures:
                    drain_uploads(block=True)

        if persistence_error is not None:
            stage = "记录同步失败"
            raise persistence_error
        failures.write()
        print(
            f"同步结果：成功 {progress.succeeded} 条，失败 {progress.failed} 条",
            flush=True,
        )
        return GARMIN_AUTH_EXIT_CODE if needs_auth else 1 if progress.failed else 0
    except Exception as error:
        report_failure(stage, error)
        return GARMIN_AUTH_EXIT_CODE if stage in {"获取 Garmin 运动", "Garmin 登录", "准备下载会话"} and is_garmin_auth_error(error) else 1
    finally:
        for resource, method in ((garmin_db, "close"), (garmin_client, "close_downloads"),
                                 (importer, "close"), (coros_client, "close")):
            if resource is not None:
                try:
                    getattr(resource, method)()
                except Exception:
                    print("会话清理失败，当前同步结果已保留。", file=sys.stderr)
        timings.write()
