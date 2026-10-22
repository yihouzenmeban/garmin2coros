"""Compatibility names for the sync task repository."""
from pathlib import Path
from config import DB_DIR
from sync.repository import SyncRepository


class GarminDB(SyncRepository):
    def __init__(self, garmin_db_name):
        super().__init__(Path(DB_DIR) / garmin_db_name)
        self.garmin_db_name = garmin_db_name

    initDB = SyncRepository.initialize
    saveActivities = SyncRepository.save_activities
    getKnownActivityIds = SyncRepository.known_ids
    updateSyncStatus = SyncRepository.mark_synced
    updateExceptionSyncStatus = SyncRepository.mark_failed

    def saveActivity(self, activity_id):
        self.save_activities([activity_id])

    def getUnSyncActivity(self):
        return self.pending_ids() or None
