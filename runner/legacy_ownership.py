"""One-time ownership repair of artifacts written by earlier root entrypoints (Linux)."""
import os
import stat
import sys
from contextlib import ExitStack

DIRS = ('scripts', 'scripts/design-profile', 'scripts/skills', 'scripts/skills/detailed-design',
        'scripts/templates', 'scripts/templates/g1', 'profiles', 'profiles/developer', 'factory')
FILES = ('profiles/developer/config.yaml', 'factory/resume-state.json')


def repair(data):
    # Resolve each component relative to a pinned directory. Never follow volume symlinks,
    # open devices, traverse other profiles or change ownership through a regular-file hardlink.
    flags = os.O_PATH | os.O_NOFOLLOW
    with ExitStack() as stack:
        base = os.open(data, flags | os.O_DIRECTORY)
        stack.callback(os.close, base)
        parents = {'': base}
        for path in (*DIRS, *FILES):
            parent, _, name = path.rpartition('/')
            if parent not in parents:
                continue
            directory = path in DIRS
            try:
                fd = os.open(name, flags | (os.O_DIRECTORY if directory else 0), dir_fd=parents[parent])
            except FileNotFoundError:
                continue
            stack.callback(os.close, fd)
            st = os.fstat(fd)
            if directory:
                parents[path] = fd
            elif not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise ValueError(f'unsafe legacy file: {path}')
            if st.st_uid == 0:
                os.chown(f'/proc/self/fd/{fd}', 10000, 10000)


if __name__ == '__main__':
    repair(sys.argv[1])
