import asyncio


async def wait_until(predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(0.01)


async def wait_for_outbox(router, sent):
    async with asyncio.timeout(5):
        while True:
            health = await router.store.outbox_health(account_id=router.account_id)
            assert not health['blocked'] and not health['dead']
            if not health['sending'] and not health['pending']:
                assert health['sent'] == sent
                return
            await asyncio.sleep(0.01)
