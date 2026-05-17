# Known LP/DeFi/stablecoin contracts to ignore
# These emit Transfer events but are NOT NFTs

BLACKLIST = {
    # Uniswap V3 Positions
    "0xc36442b4a4522e871399cd717abdd847ab11fe88",
    # Aerodrome/Velodrome LP
    "0x827922686190790b37229fd06084350e74485b72",
    # Slipstream positions
    "0x5e7bb104d84c7cb9b682aac2f3d509f5f406809a",
    # Common wrapped tokens
    "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2",  # WETH
    "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48",  # USDC
    "0xdac17f958d2ee523a2206206994597c13d831ec7",  # USDT
    "0x6b175474e89094c44da98b954eedeac495271d0f",  # DAI
}

# Skip contracts with supply above this (likely not NFTs)
MAX_REASONABLE_SUPPLY = 100000

# Skip names containing these keywords
SKIP_NAMES = [
    "position", "uniswap", "slipstream", "wrapped",
    "lp token", "liquidity", "pool", "vault",
    "staked", "receipt", "share"
]
