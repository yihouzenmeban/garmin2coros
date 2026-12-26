import hashlib


def calculate_md5_file(file_path) -> str:
    md5 = hashlib.md5()
    buffer = memoryview(bytearray(64 * 1024))
    with open(file_path, "rb", buffering=0) as source:
        while size := source.readinto(buffer):
            md5.update(buffer[:size])
    return md5.hexdigest()

