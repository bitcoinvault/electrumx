import asyncio
from array import array
from struct import pack
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from electrumx.lib.coins import BitcoinVaultBlock, BitcoinVaultRegTest
from electrumx.lib.tx import TxInput, TxOutput, TxVault, VaultTxType
from electrumx.server.block_processor import BitcoinVaultBlockProcessor, ChainError
from electrumx.server.db import BitcoinVaultDB


def tx(tag, kind=VaultTxType.NONVAULT, prev=None):
    prev_hash, prev_idx = (bytes(32), 0xffffffff) if prev is None else (prev, 0)
    txin = TxInput(prev_hash, prev_idx, b'', 0)
    return TxVault(1, [txin], [TxOutput(50, b'\x51')], 0, kind), bytes([tag]) * 32


def advance(bp, normal, alerts=()):
    header = bytes([bp.height + 2]) * 80
    bp.advance_blocks([BitcoinVaultBlock(header, header, [normal], list(alerts))])


@pytest.fixture
def open_index(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    env = SimpleNamespace(coin=BitcoinVaultRegTest, db_engine='leveldb',
                          db_dir=str(tmp_path), reorg_limit=10, cache_MB=1)
    db = None

    def close():
        if db is not None:
            db.history.close_db()
            db.utxo_db.close()

    async def open_processor():
        nonlocal db
        close()
        db = BitcoinVaultDB(env)
        daemon = Mock()
        daemon.cached_height.return_value = 5
        bp = BitcoinVaultBlockProcessor(env, db, daemon, Mock())
        await bp._first_open_dbs()
        return bp

    yield open_processor
    close()


@pytest.mark.asyncio
@pytest.mark.parametrize('flush, target', [
    ('none', 0), ('none', 1), ('partial', 0), ('partial', 1), ('full', 0),
])
async def test_recovery_across_reopened_index_and_adjacent_blocks(open_index, flush, target):
    bp = await open_index()
    funding = [tx(1), tx(2)]
    for item in funding:
        advance(bp, item)
    assert bp._recovery_tx_hash(0) == funding[0][1]
    await bp.flush(True)
    bp = await open_index()
    assert bp.db.db_height == bp.db.fs_height == bp.height == 1

    alerts = [tx(4, VaultTxType.ALERT_PENDING, funding[0][1]),
              tx(6, VaultTxType.ALERT_PENDING, funding[1][1])]
    ordinary = [tx(3), tx(5)]
    advance(bp, ordinary[0], [alerts[0]])
    if flush != 'none':
        await bp.flush(flush == 'full')
    advance(bp, ordinary[1], [alerts[1]])

    assert bp.db.fs_height == (1 if flush == 'none' else 2)
    assert bp.db.db_height == (2 if flush == 'full' else 1)
    for height, pair in enumerate(zip(ordinary, alerts), start=2):
        for ordinal, (_, tx_hash) in enumerate(pair):
            num = 2 * (height - 1) + ordinal
            assert bp._recovery_tx_hash(num) == tx_hash
            public_hash = tx_hash if height <= bp.db.db_height else None
            assert bp.db.fs_tx_hash(num) == (public_hash, height)

    expected = alerts[target][1]
    recovery = tx(7, VaultTxType.RECOVERY, funding[target][1])
    advance(bp, recovery)
    assert bp.tx_hashes[-1] == recovery[1] + expected
    await bp.flush(True)
    assert bp.db.fs_tx_hash(7) == (expected, 4)
    bp.backup_txs_and_atx([recovery], [])
    assert expected + bytes(2) in bp.utxo_cache


@pytest.mark.asyncio
@pytest.mark.parametrize('bad_hashes, bad_types', [
    (b'', False), (bytes(31), False), (bytes(64), False), (bytes(96), False),
    (None, True),
], ids=['missing', 'misaligned', 'one-extra', 'two-extra', 'missing-type'])
async def test_flush_validates_before_consuming_buffers(open_index, bad_hashes, bad_types):
    bp = await open_index()
    advance(bp, tx(1))
    await bp.flush(True)
    item = tx(2)
    advance(bp, item)
    async with bp.state_lock:
        data = bp.flush_data()
        hashes, types = data.block_tx_hashes[:], data.block_tx_types[:]
        if bad_hashes is not None:
            data.block_tx_hashes[0] = bad_hashes
        if bad_types:
            data.block_tx_types[0] = b''
        buffers = (data.headers, data.block_tx_hashes, data.block_tx_types)
        before = [buffer[:] for buffer in buffers]
        with pytest.raises(BitcoinVaultDB.DBError, match='expected 1 transaction'):
            bp.db.flush_fs(data)
        assert list(buffers) == before
        assert bp.db.fs_height == bp.db.db_height == 0
        assert bp.db.hashes_file.read(32, 32) == b''
        data.block_tx_hashes[:] = hashes
        data.block_tx_types[:] = types
    await bp.flush(True)
    assert bp.db.fs_tx_hash(1) == (item[1], 1)


@pytest.mark.asyncio
@pytest.mark.parametrize('alert_count', [1, 2])
async def test_recovery_reorg_restores_each_pending_outpoint(open_index, monkeypatch, alert_count):
    bp = await open_index()
    funding = [tx(10 + i) for i in range(alert_count + 1)]
    for item in funding:
        advance(bp, item)

    alerts, outpoints, expected = [], [], []
    for i in range(alert_count):
        alert, tx_hash = tx(20 + i, VaultTxType.ALERT_PENDING, funding[i][1])
        outputs = []
        for vout, amount in enumerate((19 + i, 29 - i)):
            script = b'\x76\xa9\x14' + bytes([1 + 2 * i + vout]) * 20 + b'\x88\xac'
            outputs.append(TxOutput(amount, script))
            outpoints.append((tx_hash, vout))
            expected.append((bp.coin.hashX_from_script(script), amount))
        alerts.append((alert._replace(outputs=outputs), tx_hash))

    advance(bp, tx(30), alerts)
    await bp.flush(True)
    old_tip = bp.tip
    before = await bp.db.lookup_utxos(outpoints)
    assert before == expected
    pending = [await bp.db.all_utxos(hashX) for hashX, _ in before]
    for (tx_hash, vout), (_, amount), (utxo,) in zip(outpoints, before, pending):
        assert (utxo.tx_hash, utxo.tx_pos, utxo.value, utxo.spend_tx_num) == (
            tx_hash, vout, amount, -1)

    recoveries = [tx(40 + i, VaultTxType.RECOVERY, funding[i][1]) for i in range(alert_count)]
    # A new alert also contributes an input record before the recovered-output suffix.
    new_alert = tx(50, VaultTxType.ALERT_PENDING, funding[-1][1])
    header = bytes(4) + old_tip + bytes(44)
    block = BitcoinVaultBlock(header, header, [tx(31), *recoveries], [new_alert])
    bp.advance_blocks([block])
    await bp.flush(True)
    bp = await open_index()
    assert await bp.db.lookup_utxos(outpoints) == [None] * len(outpoints)

    # Pin the legacy bytes from disk: each alert's outputs have no vout field.
    records = [hashX + pack('<IQi', utxo.tx_num, amount, -1)
               for (hashX, amount), (utxo,) in zip(before, pending)]
    groups = [records[j] + records[j + 1] for j in range(0, len(records), 2)]
    undo = bp.db.read_undo_info(bp.height)
    suffix = undo[(len(recoveries) + 1) * len(records[0]):]
    assert suffix in (b''.join(groups), b''.join(reversed(groups)))

    # Supply the already decoded fixture block; backup, flush and reopen use LevelDB.
    decoder = Mock(return_value=block)
    monkeypatch.setattr(bp.coin, 'block', decoder)
    bp.daemon.height = AsyncMock(return_value=bp.height)
    old_height = bp.height - 1
    await bp.reorg_chain(1)
    decoder.assert_called_once_with(block.raw, old_height + 1)
    assert await bp.db.lookup_utxos(outpoints) == before
    bp = await open_index()
    assert (bp.db.db_height, bp.db.db_tip) == (old_height, old_tip)
    assert await bp.db.lookup_utxos(outpoints) == before
    assert [await bp.db.all_utxos(hashX) for hashX, _ in before] == pending


@pytest.mark.asyncio
@pytest.mark.parametrize('storage', ['unflushed', 'history-only', 'reopened'])
async def test_sparse_alert_recovery_and_reorg(open_index, monkeypatch, storage):
    bp = await open_index()
    funding = tx(1)
    advance(bp, funding)
    alert, alert_hash = tx(2, VaultTxType.ALERT_PENDING, funding[1])
    wallet = b'\x52'
    hashX = bp.coin.hashX_from_script(wallet)
    hole = TxOutput(0, b'\x6a')
    alert = alert._replace(outputs=[hole, TxOutput(19, wallet), hole, TxOutput(31, wallet)])
    # Same on-disk h-table prefix and overlapping vout, but a different tx_num.
    other, _ = tx(3)
    other_hash = alert_hash[:4] + bytes(28)
    other = other._replace(outputs=[hole, TxOutput(7, b'\x53')])
    advance(bp, (other, other_hash), [(alert, alert_hash)])
    if storage == 'history-only':
        await bp.flush(False)
    elif storage == 'reopened':
        await bp.flush(True)
        bp = await open_index()

    recovery = tx(4, VaultTxType.RECOVERY, funding[1])
    header = bytes(4) + bp.tip + bytes(44)
    block = BitcoinVaultBlock(header, header, [recovery], [])
    bp.advance_blocks([block])
    await bp.flush(True)
    bp = await open_index()
    assert await bp.db.all_utxos(hashX) == []
    assert await bp.db.lookup_utxos([(other_hash, 1)]) == [(bp.coin.hashX_from_script(b'\x53'), 7)]

    monkeypatch.setattr(bp.coin, 'block', Mock(return_value=block))
    bp.daemon.height = AsyncMock(return_value=bp.height)
    await bp.reorg_chain(1)
    bp = await open_index()
    pending = await bp.db.all_utxos(hashX)
    assert sorted((u.tx_hash, u.tx_num, u.tx_pos, u.value, u.spend_tx_num) for u in pending) == [
        (alert_hash, 2, 1, 19, -1), (alert_hash, 2, 3, 31, -1)]
    # Recover the restored pending alert again, this time entirely from disk.
    bp.advance_blocks([block])
    await bp.flush(True)
    bp = await open_index()
    assert await bp.db.all_utxos(hashX) == []


@pytest.mark.asyncio
@pytest.mark.parametrize('sparse', [False, True], ids=['legacy', 'sparse'])
async def test_bad_recovery_undo_is_rejected_before_restoring(open_index, sparse):
    bp = await open_index()
    funding = tx(1)
    advance(bp, funding)
    alert, alert_hash = tx(2, VaultTxType.ALERT_PENDING, funding[1])
    outputs = [TxOutput(19, b'\x52'), TxOutput(31, b'\x52')]
    if sparse:
        outputs.insert(1, TxOutput(0, b'\x6a'))
    advance(bp, tx(3), [(alert._replace(outputs=outputs), alert_hash)])
    recovery = tx(4, VaultTxType.RECOVERY, funding[1])
    advance(bp, recovery)
    await bp.flush(True)
    undo = bp.db.read_undo_info(bp.height)
    size = 27  # hashX + tx_num + value + spend marker
    assert len(undo) == (4 if sparse else 3) * size
    damaged = [undo[:size - 1], undo[:-1], undo[:-size] + bytes(size)]
    if sparse:
        damaged.extend([
            undo[:-size], undo[:2 * size],           # whole output(s) lost
            undo[:size - 8] + pack('<Ii', 1, -2) + undo[size:],  # false count
            b'?' + undo[1:],                         # bad tag
            undo[size:],                             # explicit rows without header
            undo[:-4] + pack('<i', -1),              # no implicit vout allowed
            undo[:-4] + pack('<i', 0),               # duplicate explicit vout
            undo[:-4] + pack('<i', 0x10000),
        ])
    else:
        damaged.extend([undo[:-4] + pack('<i', x) for x in (0, 1, -2)])

    for bad in damaged:
        bp.db.utxo_db.put(bp.db.undo_key(bp.height), bad)
        bp = await open_index()
        with pytest.raises(ChainError):
            bp.backup_txs_and_atx([recovery], [])
        assert not bp.utxo_cache and not bp.db_deletes and not bp.touched
        assert await bp.db.all_utxos(bp.coin.hashX_from_script(b'\x52')) == []


@pytest.mark.asyncio
@pytest.mark.parametrize('positions', [(0, 1), (1, 3)], ids=['dense', 'sparse'])
async def test_confirm_reorg_then_alternate_recovery(open_index, monkeypatch, positions):
    bp = await open_index()
    funding = [tx(1), tx(2)]
    for item in funding:
        advance(bp, item)
    alert, tx_hash = tx(3, VaultTxType.ALERT_PENDING, funding[0][1])
    inputs = alert.inputs + [TxInput(funding[1][1], 0, b'', 0)]
    outputs = [TxOutput(25, b'\x52') if i in positions else TxOutput(0, b'\x6a')
               for i in range(positions[-1] + 1)]
    alert = alert._replace(inputs=inputs, outputs=outputs)
    advance(bp, tx(4), [(alert, tx_hash)])
    await bp.flush(True)
    bp = await open_index()
    wallet = bp.coin.hashX_from_script(b'\x52')
    pending = await bp.db.all_utxos(wallet)
    assert [(u.tx_num, u.tx_pos, u.spend_tx_num) for u in pending] == [(3, i, -1) for i in positions]
    header = bytes(4) + bp.tip + bytes(44)
    block = BitcoinVaultBlock(header, header, [(alert._replace(type=VaultTxType.ALERT_CONFIRMED), tx_hash)], [])
    bp.advance_blocks([block])
    await bp.flush(True)
    bp = await open_index()
    assert [(u.tx_num, u.spend_tx_num) for u in await bp.db.all_utxos(wallet)] == [(4, 0)] * 2
    undo = bp.db.read_undo_info(bp.height)
    # One locked input names a different tx, or both name the same wrong tx.
    for bad in (undo[:-4] + pack('<i', 1), undo[:23] + pack('<i', 1) + undo[27:-4] + pack('<i', 1)):
        with monkeypatch.context() as patch:
            patch.setattr(bp.db, 'read_undo_info', lambda height: bad)
            with pytest.raises(ChainError):
                bp.backup_txs_and_atx(block.transactions, [])
        assert not bp.utxo_cache and not bp.db_deletes

    monkeypatch.setattr(bp.coin, 'block', Mock(return_value=block))
    bp.daemon.height = AsyncMock(return_value=bp.height)
    await bp.reorg_chain(1)
    bp = await open_index()
    # Check keys first: all_utxos retries if a stale tx_num has no fs hash.
    for i in positions:
        assert bp.db.utxo_db.get(b'h' + tx_hash[:4] + pack('<HI', i, 3)) == wallet
        assert bp.db.utxo_db.get(b'u' + wallet + pack('<HI', i, 4)) is None
    assert await bp.db.all_utxos(wallet) == pending
    recovery, recovery_hash = tx(5, VaultTxType.RECOVERY, funding[0][1])
    advance(bp, (recovery._replace(inputs=inputs), recovery_hash))
    await bp.flush(True)
    bp = await open_index()
    assert await bp.db.all_utxos(wallet) == []


@pytest.mark.asyncio
async def test_unflushed_vouts_released_on_confirmation(open_index):
    bp = await open_index()
    funding = [tx(i + 1) for i in range(80)]
    header = bytes(80)
    bp.advance_blocks([BitcoinVaultBlock(header, header, funding, [])])
    alerts = [tx(100 + i, VaultTxType.ALERT_PENDING, item[1]) for i, item in enumerate(funding)]
    alerts[::2] = [(a._replace(outputs=[TxOutput(0, b'\x6a')]), h) for a, h in alerts[::2]]
    index = bp.unflushed_alert_vouts
    empty_bytes = index.memsize()
    advance(bp, tx(200), alerts)
    assert set(index.by_hash) == {h for _, h in alerts[1::2]}
    await bp.flush(False)
    assert len(index.by_hash) == 40 and index.memsize() > empty_bytes
    confirmed = [(a._replace(type=VaultTxType.ALERT_CONFIRMED), h) for a, h in alerts]
    bp.advance_blocks([BitcoinVaultBlock(header, header, confirmed, [])])
    assert not index.by_hash and index.memsize() == empty_bytes


@pytest.mark.asyncio
async def test_alert_index_alone_can_trigger_full_catchup_flush(open_index, monkeypatch):
    bp = await open_index()
    bp.env.cache_MB = 5
    bp._caught_up_event = asyncio.Event()
    advance(bp, tx(1))
    clock = Mock(return_value=1000)
    monkeypatch.setattr('electrumx.server.block_processor.time', SimpleNamespace(monotonic=clock))
    assert bp.check_cache_size() is None
    await bp._maybe_flush()
    index = bp.unflushed_alert_vouts
    empty_bytes = index.memsize()
    positions = array('H', range(64000))
    for i in range(40):
        index.add(bytes([i]) * 32, positions[:])
    assert index.memsize() > 5_000_000
    clock.return_value += 29
    await bp._maybe_flush()
    assert bp.db.db_height == -1
    clock.return_value += 1
    await bp._maybe_flush()
    assert bp.db.db_height == bp.height == 0 and index.memsize() == empty_bytes
