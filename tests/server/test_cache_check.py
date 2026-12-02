from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from electrumx.server import block_processor


@pytest.mark.asyncio
async def test_catchup_checks_cache_without_logging_every_check(monkeypatch):
    env = SimpleNamespace(coin=Mock(), cache_MB=10)
    bp = block_processor.BlockProcessor(env, Mock(), Mock(), Mock())
    bp.daemon.cached_height.return_value = 10
    bp._caught_up_event = Mock()
    bp._caught_up_event.is_set.return_value = False
    bp.db.fs_tx_count = bp.db.fs_height = bp.height = 0
    size = bp.db.history.unflushed_memsize
    size.return_value = 0
    bp.logger = Mock()
    bp.flush = AsyncMock()
    clock = Mock(return_value=1000)
    monkeypatch.setattr(block_processor, 'time', SimpleNamespace(time=clock, monotonic=clock))

    await bp._maybe_flush()
    size.assert_called_once()
    bp.flush.assert_not_awaited()
    size.return_value = 2_000_000  # 20% history threshold
    clock.return_value += 29
    await bp._maybe_flush()
    size.assert_called_once()
    clock.return_value += 1
    await bp._maybe_flush()
    bp.flush.assert_awaited_once_with(False)
    assert size.call_count == 2
    clock.return_value += 30
    await bp._maybe_flush()
    assert size.call_count == 3
    bp.logger.info.assert_called_once()
    clock.return_value += 240
    await bp._maybe_flush()
    assert size.call_count == 4 and bp.logger.info.call_count == 2
