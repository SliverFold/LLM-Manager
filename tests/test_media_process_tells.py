# Which process IS the backend. The media cards ask "is it running?" and Stop
# asks "which PID do I signal?" — both read the same tells, and both used to
# disagree with reality in the same way:
#
#   * a two-word tell ('basalt serve') could never match, because matching only
#     looked inside argv[0] and no argv[0] contains a space. So the manager's
#     own Basalt was invisible to both, and Stop fell through to "whoever holds
#     port 8085" - which can be a Basalt the user started by hand.
#   * the Windows override swapped in ('basalt_config.json') was an ARGUMENT,
#     not an executable, so it matched nothing either.
#   * installer._proc_started matched the whole joined cmdline (the loose rule
#     that once made a terminal command containing the word 'fugue' report the
#     backend as running) and then read /proc, which does not exist on Windows.
#
# The rules are platform-neutral by design: the matcher is one function, and
# the platform only supplies a different tell tuple (pinned per-OS below).
import subprocess
import sys
import time

import pytest

import installer


@pytest.fixture
def both_basalt_tells(monkeypatch):
    """MEDIA_PROCESS_TELL is chosen at import from the running OS, so a matcher
    test written with the POSIX argv would fail on the Windows shard. Pin both
    spellings for these tests; test_basalt_tell_keeps_its_shape below is what
    pins the real per-OS values."""
    tells = dict(installer.MEDIA_PROCESS_TELL)
    tells['basalt'] = ('basalt serve', 'basalt.exe serve')
    monkeypatch.setattr(installer, 'MEDIA_PROCESS_TELL', tells)


# ------------------------------------------------------------- the tell rule

def test_one_word_tell_has_to_be_the_executable():
    argv = ['/home/j/koboldcpp/koboldcpp', '--port', '5001']
    assert installer.tell_matches(argv, 'koboldcpp')


def test_a_shell_naming_the_backend_is_not_the_backend():
    """The rule the 'fugue' incident bought us."""
    for argv in (['bash', '-c', 'kill all koboldcpp processes'],
                 ['grep', '-r', 'koboldcpp', '/var/log'],
                 ['/bin/sh', '-c', 'curl localhost/koboldcpp']):
        assert not installer.tell_matches(argv, 'koboldcpp'), argv


def test_two_word_tell_matches_adjacent_argv_elements(both_basalt_tells):
    """'basalt serve' is the manager's start line; it was unmatchable while
    the rule was 'substring of argv[0]'."""
    argv = ['/home/j/basalt/bin/basalt', 'serve', '--config',
            '/home/j/basalt/basalt_config.json']
    assert installer.tell_matches(argv, 'basalt')


def test_quoted_phrase_is_not_an_adjacent_pair(both_basalt_tells):
    """bash -c "basalt serve" puts the whole phrase in ONE element."""
    assert not installer.tell_matches(['bash', '-c', 'basalt serve'], 'basalt')


def test_windows_start_line_matches(both_basalt_tells):
    """What install_basalt.ps1 + media_backend_start produce on Windows."""
    argv = ['C:\\Users\\j\\basalt\\basalt.exe', 'serve', '--config',
            'C:\\Users\\j\\basalt\\basalt_config.json',
            '--python', 'C:\\Users\\j\\basalt\\.venv\\Scripts\\python.exe']
    assert installer.tell_matches(argv, 'basalt')


def test_a_hand_run_basalt_is_not_the_managers(both_basalt_tells):
    """The guarantee the Windows override was written for, now actually live:
    the config file only the manager's Start passes has to be in the argv
    (MEDIA_PROCESS_ARG_TELL), on either platform. Otherwise Stop aims at a
    server the user started themselves."""
    hand_run = ['/home/j/basalt/bin/basalt', 'serve']
    assert not installer.tell_matches(hand_run, 'basalt')
    ours = ['/home/j/basalt/bin/basalt', 'serve', '--config',
            '/home/j/basalt/basalt_config.json']
    assert installer.tell_matches(ours, 'basalt')


def test_arg_tell_accepts_the_flag_however_the_path_is_spelled(both_basalt_tells):
    for path in ('basalt_config.json', '/home/j/basalt/basalt_config.json',
                 'C:\\Users\\j\\basalt\\basalt_config.json'):
        argv = ['/x/basalt', 'serve', '--config', path]
        assert installer.tell_matches(argv, 'basalt'), path
    # a file merely CONTAINING the name is not it
    assert not installer.tell_matches(
        ['/x/basalt', 'serve', '--config', '/x/not_basalt_config.json'], 'basalt')


def test_basalt_tell_keeps_its_shape():
    """Pins what the matcher depends on per platform: a 'serve' pair plus a
    required argument. Drop either and the hand-run guarantee dies silently."""
    tell = installer.MEDIA_PROCESS_TELL['basalt']
    assert any(t.endswith('serve') and ' ' in t for t in tell), tell
    assert 'basalt_config.json' in installer.MEDIA_PROCESS_ARG_TELL['basalt']


# ----------------------------------------------------------- start time

def test_proc_started_reports_a_real_start_time(monkeypatch):
    """Was /proc arithmetic, which returned None for every Windows call - and
    since MEDIA_RUN_SINCE only covers manager-launched backends, a backend the
    user had started showed zero images/videos/audio instead of the counts."""
    proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(5)'])
    slug = 'koboldcpp'
    try:
        monkeypatch.setitem(installer.LAUNCHED_MEDIA_PIDS, slug, proc.pid)
        started = installer._proc_started(slug)
        assert started is not None
        # The upper bound needs slack on Windows. psutil turns a FILETIME
        # (100-ns ticks since 1601) into an epoch float there, and the
        # conversion can land a fraction of a millisecond AHEAD of a
        # time.time() read taken afterwards; the shard failed on
        # 1797556531.9274893 vs 1797556531.9272094. Nothing is wrong with the
        # reading - a bad epoch would be off by hours, not 0.3 ms - so give it
        # a tolerance rather than pretending the clock is exact.
        upper = time.time() + (2.0 if installer.pc.IS_WINDOWS else 0.0)
        assert time.time() - 60 <= started <= upper
    finally:
        proc.kill()
        proc.wait()
