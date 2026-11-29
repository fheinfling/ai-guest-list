"""Remaining sync-layer tests that do not depend on profile-endpoint ownership proof."""
import threading

from acctsw import claudesync, identity


def test_newest_empty_is_unknown():
    assert claudesync.newest([]) is None


def test_cached_identity_reads_both_maps_under_tracker_lock(ctx):
    t = claudesync.tracker(ctx)
    local = threading.local()
    class Lock:
        def __enter__(self):
            local.held = True
        def __exit__(self, *_):
            local.held = False
    class Checked(dict):
        def get(self, key, *args):
            assert getattr(local, 'held', False), 'cache read requires tracker lock'
            return super().get(key, *args)
    t.lock = Lock()
    t.proofs = Checked()
    t.seen = Checked({None: claudesync.Seen(None, None)})
    assert claudesync.cached_identity(ctx) == identity.ClaudeLiveIdentity(None, None)
