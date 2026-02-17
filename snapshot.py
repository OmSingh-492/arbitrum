import os, json, time, sys, requests
from dotenv import load_dotenv
from web3 import Web3

load_dotenv()

RPC_URL = os.getenv("RPC_URL", "https://bold-alien-resonance.arbitrum-mainnet.quiknode.pro/05afd6f2f2b47352bd762600bd84bd840c2c599d")
WSS_URL = os.getenv("WSS_URL", "wss://bold-alien-resonance.arbitrum-mainnet.quiknode.pro/05afd6f2f2b47352bd762600bd84bd840c2c599d")
SUBGRAPH_API_KEY = os.getenv("SUBGRAPH_API_KEY", "")
UNISWAP_V3_FACTORY = "0x1F98431c8aD98523631AE4a59f267346ea31F984"
MULTICALL3 = "0xcA11bde05977b3631167028862bE2a173976CA11"

SUBGRAPH_ID = "FbCGRftH4a3yZugY7TnbYgPJVEv2LvMT6oF1fxPe9aJM"
FEE_TO_TICK_SPACING = {100: 1, 500: 10, 3000: 60, 10000: 200}

w3 = Web3(Web3.HTTPProvider(RPC_URL))

MULTICALL3_ABI = json.loads('[{"inputs":[{"components":[{"name":"target","type":"address"},{"name":"callData","type":"bytes"}],"name":"calls","type":"tuple[]"}],"name":"aggregate","outputs":[{"name":"blockNumber","type":"uint256"},{"name":"returnData","type":"bytes[]"}],"stateMutability":"view","type":"function"}]')

multicall_contract = w3.eth.contract(address=MULTICALL3, abi=MULTICALL3_ABI)

SESSION = requests.Session()

# Hardcoded 4-byte function selectors (keccak256 of signature, first 4 bytes)
# These are universal across all Uniswap V3 pools and ERC20 tokens.
SLOT0_CD = "0x3850c7bd"
LIQUIDITY_CD = "0x1a686502"
TICK_SPACING_CD = "0xd0c93a7c"
SYMBOL_CD = "0x95d89b41"
DECIMALS_CD = "0x313ce567"


def encode_ticks_cd(tick):
    tick_bytes = tick.to_bytes(32, "big", signed=True)
    return "0xf30dba93" + tick_bytes.hex()


def progress_bar(current, total, label="", width=40, extra=""):
    pct = current / total if total > 0 else 0
    filled = int(width * pct)
    bar = "█" * filled + "░" * (width - filled)
    sys.stdout.write(f"\r  [{bar}] {pct*100:5.1f}% | {label} | {extra}")
    sys.stdout.flush()


# === POOL DISCOVERY ===

def discover_pools_subgraph():
    if not SUBGRAPH_API_KEY:
        print("  No SUBGRAPH_API_KEY set.")
        return None
    url = f"https://gateway.thegraph.com/api/{SUBGRAPH_API_KEY}/subgraphs/id/{SUBGRAPH_ID}"
    pools = []
    skip = 0
    batch_size = 1000
    while True:
        query = {"query": f"""{{
            pools(first: {batch_size}, skip: {skip}, orderBy: id) {{
                id
                token0 {{ id symbol decimals }}
                token1 {{ id symbol decimals }}
                feeTier
            }}
        }}"""}
        try:
            resp = SESSION.post(url, json=query, headers={"Content-Type": "application/json"}, timeout=30)
            data = resp.json()
        except Exception as e:
            print(f"\n  Subgraph request failed: {e}")
            return None
        if "errors" in data:
            print(f"\n  Subgraph error: {data['errors']}")
            return None
        batch = data.get("data", {}).get("pools", [])
        if not batch:
            break
        for p in batch:
            fee = int(p["feeTier"])
            pools.append({
                "address": Web3.to_checksum_address(p["id"]),
                "token0": Web3.to_checksum_address(p["token0"]["id"]),
                "token1": Web3.to_checksum_address(p["token1"]["id"]),
                "fee": fee,
                "tick_spacing": FEE_TO_TICK_SPACING.get(fee, 60),
                "token0_symbol": p["token0"]["symbol"],
                "token0_decimals": int(p["token0"]["decimals"]),
                "token1_symbol": p["token1"]["symbol"],
                "token1_decimals": int(p["token1"]["decimals"]),
            })
        skip += batch_size
        print(f"  Fetched {len(pools)} pools...")
        if len(batch) < batch_size:
            break
    return pools


# === MULTICALL ===

def chunked(lst, n):
    for i in range(0, len(lst), n):
        yield lst[i:i+n]


def multicall(calls, block, label=""):
    results = []
    batches = list(chunked(calls, 150))
    for bi, batch in enumerate(batches):
        formatted = []
        for c in batch:
            addr = Web3.to_checksum_address(c["target"])
            cd = c["calldata"]
            if isinstance(cd, str):
                cd = bytes.fromhex(cd[2:]) if cd.startswith("0x") else bytes.fromhex(cd)
            formatted.append((addr, cd))
        try:
            raw = multicall_contract.functions.aggregate(formatted).call(block_identifier=block)
            results.extend(raw[1])
        except Exception as e:
            print(f"\n  Multicall batch {bi+1} failed: {e}")
            results.extend([b""] * len(batch))
        if label:
            progress_bar(bi + 1, len(batches), label, extra=f"batch {bi+1}/{len(batches)}  ")
    if label:
        print()
    return results


def compute_price(sqrt_price_x96, decimals0, decimals1):
    if sqrt_price_x96 == 0:
        return 0.0
    price = (sqrt_price_x96 / (2**96)) ** 2
    return price * (10**decimals0) / (10**decimals1)


# === TOKEN METADATA ===

def fetch_token_metadata(pools, block):
    token_addrs = list({p["token0"] for p in pools} | {p["token1"] for p in pools})
    print(f"  {len(token_addrs)} unique tokens")

    if all("token0_symbol" in p for p in pools):
        metadata = {}
        for p in pools:
            metadata[p["token0"].lower()] = {"symbol": p["token0_symbol"], "decimals": p["token0_decimals"]}
            metadata[p["token1"].lower()] = {"symbol": p["token1_symbol"], "decimals": p["token1_decimals"]}
        print("  Using metadata from subgraph.")
        return metadata

    calls = []
    for addr in token_addrs:
        calls.append({"target": addr, "calldata": SYMBOL_CD})
        calls.append({"target": addr, "calldata": DECIMALS_CD})

    raw = multicall(calls, block, label=f"{len(token_addrs)} tokens")

    metadata = {}
    for i, addr in enumerate(token_addrs):
        try:
            sym_raw, dec_raw = raw[i*2], raw[i*2+1]
            if not sym_raw or not dec_raw:
                metadata[addr.lower()] = {"symbol": "???", "decimals": 18}
                continue
            try:
                symbol = w3.codec.decode(["string"], sym_raw)[0]
            except Exception:
                symbol = sym_raw[:32].decode("utf-8", errors="ignore").strip("\x00").strip() or "???"
            decimals = w3.codec.decode(["uint8"], dec_raw)[0]
            metadata[addr.lower()] = {"symbol": symbol, "decimals": decimals}
        except Exception:
            metadata[addr.lower()] = {"symbol": "???", "decimals": 18}
    return metadata


# === POOL STATES ===

def fetch_pool_states(pools, token_meta, block):
    calls = []
    for p in pools:
        calls.append({"target": p["address"], "calldata": SLOT0_CD})
        calls.append({"target": p["address"], "calldata": LIQUIDITY_CD})
        calls.append({"target": p["address"], "calldata": TICK_SPACING_CD})

    raw = multicall(calls, block, label=f"{len(pools)} pools")

    states = {}
    skipped = 0
    for i, p in enumerate(pools):
        try:
            slot0_raw = raw[i * 3]
            liq_raw = raw[i * 3 + 1]
            ts_raw = raw[i * 3 + 2]
            if not slot0_raw or not liq_raw:
                skipped += 1
                continue
            slot0 = w3.codec.decode(["uint160","int24","uint16","uint16","uint16","uint8","bool"], slot0_raw)
            liq = w3.codec.decode(["uint128"], liq_raw)[0]
            try:
                tick_spacing = w3.codec.decode(["int24"], ts_raw)[0]
            except Exception:
                tick_spacing = p["tick_spacing"]
            t0 = token_meta.get(p["token0"].lower(), {"symbol": "???", "decimals": 18})
            t1 = token_meta.get(p["token1"].lower(), {"symbol": "???", "decimals": 18})
            states[p["address"].lower()] = {
                "address": p["address"],
                "token0": {"address": p["token0"], "symbol": t0["symbol"], "decimals": t0["decimals"]},
                "token1": {"address": p["token1"], "symbol": t1["symbol"], "decimals": t1["decimals"]},
                "fee": p["fee"],
                "tick_spacing": tick_spacing,
                "sqrt_price_x96": slot0[0],
                "tick": slot0[1],
                "liquidity": liq,
                "price": compute_price(slot0[0], t0["decimals"], t1["decimals"]),
                "ticks": {},
            }
        except Exception:
            skipped += 1
    if skipped:
        print(f"  Skipped {skipped} pools.")
    return states


# === TICK DATA ===

def fetch_ticks_for_pools(states, block):
    active = {k: v for k, v in states.items() if v["liquidity"] > 0}
    print(f"  {len(active)} active pools")

    all_calls, call_map = [], []
    for addr, state in active.items():
        spacing = state["tick_spacing"]
        current = state["tick"]
        lower = (current // spacing - 50) * spacing
        upper = (current // spacing + 50) * spacing
        for t in range(lower, upper + spacing, spacing):
            all_calls.append({"target": addr, "calldata": encode_ticks_cd(t)})
            call_map.append((addr, t))

    raw = multicall(all_calls, block, label=f"{len(all_calls)} ticks")

    initialized = 0
    for i, (addr, t) in enumerate(call_map):
        try:
            if not raw[i]:
                continue
            decoded = w3.codec.decode(["uint128","int128","uint256","uint256","int56","uint160","uint32","bool"], raw[i])
            if decoded[7]:
                states[addr]["ticks"][t] = {"liquidity_gross": decoded[0], "liquidity_net": decoded[1]}
                initialized += 1
        except Exception:
            pass
    print(f"  {initialized} initialized ticks found.")


# === PRINT ===

def print_sample(states, n=3):
    print(f"\n{'='*70}")
    print(f"SNAPSHOT COMPLETE: {len(states)} pools captured")
    print(f"{'='*70}\n")

    active = {k: v for k, v in states.items() if v["liquidity"] > 0}
    sorted_pools = sorted(active.values(), key=lambda x: x["liquidity"], reverse=True)

    for i, pool in enumerate(sorted_pools[:n]):
        print(f"--- Pool {i+1}: {pool['token0']['symbol']}/{pool['token1']['symbol']} ---")
        print(f"  Address:        {pool['address']}")
        print(f"  Fee:            {pool['fee'] / 10000}%")
        print(f"  Tick spacing:   {pool['tick_spacing']}")
        print(f"  Current tick:   {pool['tick']}")
        print(f"  sqrtPriceX96:   {pool['sqrt_price_x96']}")
        print(f"  Price:          {pool['price']:.6f} {pool['token1']['symbol']} per {pool['token0']['symbol']}")
        print(f"  Liquidity:      {pool['liquidity']}")
        print(f"  Init. ticks:    {len(pool['ticks'])}")
        if pool["ticks"]:
            for tick_idx, td in list(pool["ticks"].items())[:3]:
                print(f"    tick {tick_idx}: liqNet={td['liquidity_net']}, liqGross={td['liquidity_gross']}")
        print()
    print(f"Active: {len(active)} | Inactive: {len(states) - len(active)}")


# === MAIN ===

def main():
    print(f"RPC (state):  {RPC_URL[:50]}...")
    print(f"Subgraph key: {'set' if SUBGRAPH_API_KEY else 'NOT SET'}")
    print(f"Connected:    {w3.is_connected()}\n")

    latest = w3.eth.block_number
    print(f"Latest block: {latest:,}\n")

    print("Phase 1: Discovering pools...")
    pools = discover_pools_subgraph()
    if pools is None:
        print("  Subgraph failed. Cannot proceed.")
        return {}
    print(f"  Total: {len(pools)}\n")

    if not pools:
        print("No pools discovered.")
        return {}

    block = w3.eth.block_number
    print(f"Pinning snapshot to block: {block:,}\n")

    print("Phase 2: Token metadata...")
    token_meta = fetch_token_metadata(pools, block)
    print(f"  Done: {len(token_meta)} tokens.\n")

    print("Phase 3: Pool states...")
    states = fetch_pool_states(pools, token_meta, block)
    print(f"  Done: {len(states)} pools.\n")

    print("Phase 4: Tick data...")
    fetch_ticks_for_pools(states, block)

    print_sample(states)
    return states


if __name__ == "__main__":
    states = main()