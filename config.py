"""
Mint Sniper - Configuration loader
Loads wallet, RPC, and chain settings from .env
"""
import os
from pathlib import Path
from dotenv import load_dotenv

# Load .env from project root
load_dotenv(Path(__file__).parent / ".env")

# Required
PRIVATE_KEY = os.getenv("PRIVATE_KEY", "")
RPC_URL = os.getenv("RPC_URL", "")

# Optional
FLASHBOTS_RPC = os.getenv("FLASHBOTS_RPC", "")

# Chain configs
CHAINS = {
    "ethereum": {"chain_id": 1, "rpc_fallback": "https://ethereum-rpc.publicnode.com"},
    "base": {"chain_id": 8453, "rpc_fallback": "https://mainnet.base.org"},
    "arbitrum": {"chain_id": 42161, "rpc_fallback": "https://arb1.arbitrum.io/rpc"},
    "optimism": {"chain_id": 10, "rpc_fallback": "https://mainnet.optimism.io"},
}

# Known mint platform contracts
KNOWN_MINT_CONTRACTS = {
    # OpenSea SeaDrop v2
    "0x00005EA00Ac477B1030CE78506496e8C2dE24bf5": "seadrop_v2",
    # Thirdweb
    "0x5FF137D4b0FDCD49DcA30c7CF57E578a026d2789": "thirdweb",
}

# Known function selectors
MINT_SELECTORS = {
    "4b61cd6f": {"name": "mintPublic", "platform": "seadrop_v2", "params": "address,address,address,uint256"},
    "1249c58b": {"name": "mint", "platform": "generic", "params": ""},
    "a0712d68": {"name": "mint", "platform": "generic", "params": "uint256"},
    "40c10f19": {"name": "mint", "platform": "generic", "params": "address,uint256"},
    "6a627842": {"name": "mint", "platform": "generic", "params": "address"},
    "d85d3d27": {"name": "publicMint", "platform": "generic", "params": "uint256"},
    "84bb1e42": {"name": "mintPublic", "platform": "generic", "params": "uint256"},
    "2db11544": {"name": "mint", "platform": "generic", "params": "uint256"},
}
