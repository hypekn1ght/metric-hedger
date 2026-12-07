"""Read Metric v1 bin inventory at a single confirmed block."""
from eth_abi import decode, encode
from eth_hash.auto import keccak

from .config import address, rpc_url
from .http import get_json
from .model import D, LP, HedgeError, positive

FACTORY = "0x2a53833cc95548cf52c7b159110e22d3a9018f32"
Q64 = D(2**64)
MAX_BINS = 4096
BATCH_SIZE = 256
POOL_IMMUTABLE_TYPES = ("address",) * 3 + ("uint256",) * 5 + ("address", "int256", "int256") + (
    "address",
) * 7 + ("uint256",) * 6


def position_slot(owner, salt, bin_index):
    key = keccak(encode(("address", "uint80", "int16"), (owner, salt, bin_index)))
    return keccak(encode(("bytes32", "uint256"), (key, 6)))


class Metric:
    def __init__(self, config):
        self.url = rpc_url(config)
        self.config = config
        self.pool = config["pool"]

    def rpc(self, method, *params):
        result = get_json("Metric RPC", self.url, body={
            "jsonrpc": "2.0", "id": 1, "method": method, "params": params,
        })
        if not isinstance(result, dict) or "result" not in result or result["result"] is None:
            raise HedgeError(f"Metric RPC {method} failed")
        return result["result"]

    def call(self, contract, block, signature, types=(), args=(), returns=(), sender=None):
        calldata = keccak(signature.encode())[:4] + encode(types, args)
        tx = {"to": contract, "data": "0x" + calldata.hex()}
        if sender:
            tx["from"] = sender
        result = self.rpc("eth_call", tx, block)
        return decode(returns, bytes.fromhex(result[2:]))

    def read(self):
        cfg = self.config
        if int(self.rpc("eth_chainId"), 16) != cfg["chain_id"]:
            raise HedgeError("Metric RPC is on the wrong chain")
        number = int(self.rpc("eth_blockNumber"), 16) - int(cfg.get("confirmations", 3))
        block = hex(number)
        header = self.rpc("eth_getBlockByNumber", block, False)

        registered, = self.call(FACTORY, block, "isPool(address)", ("address",), (self.pool,), ("bool",))
        if not registered:
            raise HedgeError("Pool is outside Metric's registered v1 factory")
        immutables = self.call(self.pool, block, "getImmutables()", returns=POOL_IMMUTABLE_TYPES)
        factory, token0, token1 = map(address, immutables[:3])
        if factory != FACTORY or {token0, token1} != {cfg["equity_token"], cfg["stable_token"]}:
            raise HedgeError("Registered pool token addresses differ from config")
        low, high = immutables[9:11]
        if not -32768 <= low <= high <= 32767 or high - low + 1 > MAX_BINS:
            raise HedgeError(f"Pool bin interval exceeds the supported {MAX_BINS} bins")
        decimals0, = self.call(token0, block, "decimals()", returns=("uint8",))
        decimals1, = self.call(token1, block, "decimals()", returns=("uint8",))
        if not all(6 <= value <= 18 for value in (decimals0, decimals1)):
            raise HedgeError("Unsupported Metric token decimals")

        amount0, amount1, bins = 0, 0, 0
        for salt in cfg["salts"]:
            positions = []
            for start in range(low, high + 1, BATCH_SIZE):
                indices = range(start, min(start + BATCH_SIZE, high + 1))
                slots = [position_slot(cfg["owner"], salt, index) for index in indices]
                words, = self.call(self.pool, block, "extsload(bytes32[])", ("bytes32[]",),
                                   (slots,), ("bytes32[]",))
                positions.extend((i, int.from_bytes(w, "big")) for i, w in zip(indices, words, strict=True) if any(w))
            if positions:
                ids, shares = zip(*positions)
                # Simulate the exact pool withdrawal from the owner. Only eth_call is sent.
                withdrawn0, withdrawn1 = self.call(
                    self.pool, block, "removeLiquidity(address,uint80,(int256[],uint256[]),bytes)",
                    ("address", "uint80", "(int256[],uint256[])", "bytes"),
                    (cfg["owner"], salt, (ids, shares), b""), ("uint256", "uint256"), sender=cfg["owner"],
                )
                amount0 += withdrawn0
                amount1 += withdrawn1
                bins += len(positions)

        shares_per_token = cfg["shares_per_token"]
        if cfg["multiplier"] == "bstocks-ui":
            multiplier, = self.call(cfg["equity_token"], block, "uiMultiplier()", returns=("uint256",))
            shares_per_token *= positive(multiplier).scaleb(-18)

        if self.rpc("eth_getBlockByNumber", block, False)["hash"] != header["hash"]:
            raise HedgeError("Metric block changed while reading the position")

        quote = get_json("Metric quote", f"https://api.metric.xyz/public/v1/evm/{cfg['chain_id']}/{self.pool}/bid_ask?depth=false")
        if address(quote["poolAddress"]) != self.pool or quote["priceProviderStatus"] != "healthy":
            raise HedgeError("Metric pool price provider is unavailable")
        bid, ask = positive(quote["bidAdj"]) / Q64, positive(quote["askAdj"]) / Q64
        if bid > ask:
            raise HedgeError("Metric returned a crossed quote")
        amount0, amount1 = D(amount0).scaleb(-decimals0), D(amount1).scaleb(-decimals1)
        stable_usd = cfg["stable_usd_assumption"]
        if token0 == cfg["equity_token"]:
            equity, stable, equity_price = amount0, amount1, bid * stable_usd
        else:
            equity, stable, equity_price = amount1, amount0, stable_usd / ask
        return LP(
            quote["pair"], number, int(header["timestamp"], 16), int(quote["serverTs"]),
            equity, stable, equity_price, equity * shares_per_token, shares_per_token,
            equity * equity_price + stable * stable_usd, bins,
        )


def discover(owner):
    """Use Metric's public app index to locate positions for setup."""
    from concurrent.futures import ThreadPoolExecutor

    owner = address(owner)
    def lookup(chain):
        endpoint = f"https://api.metric.xyz/public/v1/evm/{chain}/positions/{owner}?contract_version=v1"
        result = get_json("Metric position index", endpoint)
        if not isinstance(result, list):
            raise HedgeError("Metric returned an unexpected position index response")
        return [{
            "chain": chain, "pool": address(position["poolAddress"]), "owner": address(position["provider"]),
            "salt": str(position["salt"]), "token0": address(position["token0"]),
            "token1": address(position["token1"]), "bins": len(position["bins"]),
        } for position in result if address(position["provider"]) == owner and position["bins"]]
    with ThreadPoolExecutor(max_workers=3) as executor:
        return [row for rows in executor.map(lookup, (1, 56, 4663)) for row in rows]
