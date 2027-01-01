"""Host-independent tests for the macOS dashboard meters."""
from collections import namedtuple
from unittest.mock import patch

import platform_compat as pc


GiB = 1024 ** 3
Memory = namedtuple('Memory', 'total available used percent')
Usage = namedtuple('Usage', 'total used free percent')
Partition = namedtuple('Partition', 'device mountpoint fstype')


def test_mac_memory_matches_available_based_percent():
    memory = Memory(16 * GiB, 4 * GiB, 9 * GiB, 75.0)
    with patch.object(pc.psutil, 'virtual_memory', return_value=memory):
        with patch.object(pc, 'IS_MAC', True):
            assert pc.system_memory().used == 12 * GiB
        with patch.object(pc, 'IS_MAC', False):
            assert pc.system_memory() is memory


def test_mac_disk_summary_and_local_mounts():
    parts = [
        Partition('/dev/disk3s1s1', '/', 'apfs'),
        Partition('/dev/disk3s5', '/System/Volumes/Data', 'apfs'),
        Partition('/dev/disk3s2', '/System/Volumes/Preboot', 'apfs'),
        Partition('//server/share', '/Volumes/Share', 'smbfs'),
        Partition('/dev/disk4s1', '/Volumes/Backup', 'apfs'),
        Partition('/dev/disk5s1', '/Volumes/Gone', 'exfat'),
    ]
    root = Usage(100 * GiB, 5 * GiB, 25 * GiB, 16.7)
    backup = Usage(40 * GiB, 10 * GiB, 30 * GiB, 25.0)

    def usage(path):
        if path == '/Volumes/Gone':
            raise OSError
        return {'/': root, '/Volumes/Backup': backup}[path]

    with patch.object(pc, 'IS_MAC', True), patch.object(pc, 'IS_WINDOWS', False), \
            patch.object(pc.psutil, 'disk_partitions', return_value=parts), \
            patch.object(pc.psutil, 'disk_usage', side_effect=usage):
        summary, disks = pc.system_storage(None)
        assert summary.used == 75 * GiB
        assert summary.percent == 75.0
        assert [d['mount'] for d in disks] == ['/', '/Volumes/Backup']
        assert disks[0] == {
            'device': '/dev/disk3s1s1', 'label': '/', 'model': '', 'fstype': 'apfs',
            'mount': '/', 'size_gb': 100.0, 'total_gb': 100.0,
            'used_gb': 75.0, 'percent': 75.0,
        }
        assert disks[1]['used_gb'] == 10.0


def test_mac_disk_enumeration_failure_keeps_root():
    with patch.object(pc.psutil, 'disk_partitions', side_effect=OSError):
        disks = pc.macos_disks(Usage(0, 0, 0, 0.0))
        assert len(disks) == 1
        assert disks[0]['mount'] == '/'


def test_non_mac_disk_summary_is_unchanged():
    usage = Usage(100, 50, 40, 55.6)
    with patch.object(pc, 'IS_MAC', False), \
            patch.object(pc.psutil, 'disk_usage', return_value=usage) as read:
        summary, disks = pc.system_storage(lambda: [1])
        assert summary is usage
        assert disks == [1]
        read.assert_called_once_with(pc.root_path())
