"""Fire simultaneous hold requests for one slot and check that exactly one wins."""

import argparse
import asyncio
import sys

import httpx


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--doctor-id", required=True)
    parser.add_argument("--date", required=True, help="YYYY-MM-DD")
    parser.add_argument("--slot-id", required=True)
    parser.add_argument("--callers", type=int, default=2)
    return parser.parse_args()


async def place_hold(client: httpx.AsyncClient, args: argparse.Namespace, caller_id: str):
    return await client.post(
        "/holds",
        json={
            "slot_id": args.slot_id,
            "doctor_id": args.doctor_id,
            "date": args.date,
            "caller_id": caller_id,
        },
    )


def show(response: httpx.Response) -> str:
    try:
        return str(response.json())
    except ValueError:
        return response.text


async def start_call(client: httpx.AsyncClient) -> str:
    response = await client.post("/calls")
    response.raise_for_status()
    return response.json()["caller_id"]


async def main() -> int:
    args = parse_args()

    async with httpx.AsyncClient(base_url=args.base_url, timeout=10) as client:
        print(f"== Step 0: starting {args.callers} calls via POST /calls ==")
        callers = await asyncio.gather(*(start_call(client) for _ in range(args.callers)))
        for caller in callers:
            print(f"started {caller}")

        print(f"\n== Step 1: {len(callers)} callers holding slot {args.slot_id} at once ==")
        results = await asyncio.gather(
            *(place_hold(client, args, caller) for caller in callers),
            return_exceptions=True,
        )

        print("\n== Step 2: responses ==")
        winners, conflicts, other = [], 0, 0
        for caller, result in zip(callers, results):
            if isinstance(result, Exception):
                print(f"{caller}: request failed: {result!r}")
                other += 1
                continue
            token = None
            if result.status_code == 200:
                token = result.json().get("hold_token")
            print(f"{caller}: status={result.status_code} hold_token={token} {show(result)}")
            if result.status_code == 200:
                winners.append(caller)
            elif result.status_code == 409:
                conflicts += 1
            else:
                other += 1

        print("\n== Step 3: summary ==")
        print(f"200 (held):     {len(winners)}")
        print(f"409 (conflict): {conflicts}")
        if other:
            print(f"other/errors:   {other}")
        passed = len(winners) == 1
        print("RESULT: PASS" if passed else "RESULT: FAIL (expected exactly one 200)")

        print("\n== Step 4: is the slot hidden from GET /slots? ==")
        response = await client.get(
            "/slots", params={"doctor_id": args.doctor_id, "date": args.date}
        )
        if response.status_code == 200:
            slot_ids = [slot["slot_id"] for slot in response.json()["slots"]]
            hidden = args.slot_id not in slot_ids
            print(f"slot {args.slot_id} hidden: {hidden}" + ("" if hidden else "  <-- expected hidden"))
        else:
            print(f"GET /slots returned {response.status_code} {show(response)}")

        print("\n== Step 5: release the winner's hold ==")
        if winners:
            winner = winners[0]
            response = await client.delete(
                f"/holds/{args.slot_id}", params={"caller_id": winner}
            )
            print(f"{winner}: {response.status_code} {show(response)}")
        else:
            print("no winner, nothing to release")

    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
