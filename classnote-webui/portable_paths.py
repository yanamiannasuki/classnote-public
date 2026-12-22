"""Separate packaged source files from writable user data when requested."""
import os


def code_root(data_root):
    return os.path.abspath(os.environ.get("CLASSNOTE_CODE_ROOT") or data_root)


def source_dir(data_root):
    return os.path.join(code_root(data_root), "src")
