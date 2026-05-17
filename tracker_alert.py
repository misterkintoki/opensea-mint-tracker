"""
🔍 Fresh Mint Tracker — ALERT ONLY (no auto-mint)
Monitors EVM chains for fresh mints, scores them, sends Telegram alerts.

Adapted from mint-sniper/tracker.py — auto-mint stripped, format updated.
"""
import json
import time
import asyncio
import aiohttp
import logging
from pathlib import Path
from web3 import Web3
from web3.middleware import ExtraDataToPOAMiddleware
from collections import defaultdict
from datetime import datetime, timezone

from blacklist import BLACKLIST, MAX_REASONABLE_SUPPLY, SKIP_NAMES

# Setup logging
LOG_DIR = Path(__file__).parent
log = logging.getLogger('mint_tracker')  # Explicit name instead of __name__
log.propagate = False  # Prevent duplicate logs from root logger
if not log.handlers:  # Only configure if not already configured
    log.setLevel(logging.INFO)
    formatter = logging.Formatter('%(asctime)s | %(levelname)s | %(message)s')
    
    # File handler only (systemd captures stdout/stderr separately)
    fh = logging.FileHandler(LOG_DIR / 'tracker.log')
    fh.setFormatter(formatter)
    log.addHandler(fh)

# Load config
CONFIG_PATH = Path(__file__).parent / 'tracker_config.json'
CONFIG = json.loads(CONFIG_PATH.read_text())

# ERC-721 Transfer event
TRANSFER_TOPIC = '0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'
ZERO_ADDRESS = '0x' + '0' * 64

# ABI fragments
ERC721_ABI = [
    {"inputs": [], "name": "totalSupply", "outputs": [{"type": "uint256"}], "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "name", "outputs": [{"type": "string"}], "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "symbol", "outputs": [{"type": "string"}], "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "owner", "outputs": [{"type": "address"}], "stateMutability": "view", "type": "function"},
    {"inputs": [{"type": "uint256"}], "name": "tokenURI", "outputs": [{"type": "string"}], "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "maxSupply", "outputs": [{"type": "uint256"}], "stateMutability": "view", "type": "function"},
]

# Proxy detection
PROXY_SLOTS = [
    '0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc',
    '0x7050c9e0f4ca769c69bd3a8ef740bc37934f8e2c036e5a723fd8ee048ed3f8c3',
]


class MintEvent:
    """Detected mint event."""
    def __init__(self, contract, minter, token_id, tx_hash, block_number, chain):
        self.contract = contract
        self.minter = minter
        self.token_id = token_id
        self.tx_hash = tx_hash
        self.block_number = block_number
        self.chain = chain
        self.timestamp = time.time()


class ContractInfo:
    """Cached contract analysis."""
    def __init__(self):
        self.name = ""
        self.symbol = ""
        self.total_supply = 0
        self.max_supply = 0
        self.owner = ""
        self.is_proxy = False
        self.is_verified = False
        self.contract_name = ""
        self.mint_price = 0.0
        self.minters = set()
        self.mint_times = []
        self.velocity_history = []
        self.opensea_verified = False
        self.opensea_floor = 0.0
        self.has_socials = False
        self.socials_website = ""
        self.socials_twitter = ""
        self.is_multisig = False
        self.is_transferable = True
        self.score = 0
        self.risk_flags = []
        self.last_alert_time = 0
        self.first_seen = time.time()
        self.deploy_timestamp = 0  # actual on-chain deploy time


class FreshMintTracker:
    def __init__(self):
        self.contracts = {}  # {chain: {address: ContractInfo}}
        self.w3_clients = {}
        self.session = None
        self.alerted = set()
        self.dedup_file = LOG_DIR / 'alerted.json'
        self._load_alerted()

        # Initialize Web3 clients
        for chain, cfg in CONFIG['chains'].items():
            if cfg.get('enabled'):
                try:
                    w3 = Web3(Web3.HTTPProvider(cfg['rpc']))
                    if chain in ['base', 'arbitrum', 'optimism', 'zora', 'blast']:
                        w3.middleware_onion.inject(ExtraDataToPOAMiddleware, layer=0)
                    self.w3_clients[chain] = w3
                    self.contracts[chain] = {}
                except Exception as e:
                    log.warning(f"⚠️ Failed to connect {chain}: {e}")

        log.info(f"🔍 Tracker initialized with {len(self.w3_clients)} chains")

    def _load_alerted(self):
        """Load dedup dict (entry → timestamp). Migrates legacy list format."""
        if self.dedup_file.exists():
            try:
                data = json.loads(self.dedup_file.read_text())
                if isinstance(data, list):
                    # Legacy format: list of [chain, address] — migrate to dict with current ts
                    now = time.time()
                    self.alerted = {f"{x[0]}:{x[1]}": now for x in data}
                elif isinstance(data, dict):
                    self.alerted = data
                else:
                    self.alerted = {}
            except Exception:
                self.alerted = {}
        else:
            self.alerted = {}

        # Expire entries older than configured TTL (default 24h)
        ttl = CONFIG.get('alert_dedup_ttl_seconds', 86400)
        now = time.time()
        before = len(self.alerted)
        self.alerted = {k: v for k, v in self.alerted.items() if now - v < ttl}
        expired = before - len(self.alerted)
        if expired > 0:
            log.info(f"🔄 Dedup: expired {expired} entries (TTL {ttl}s)")
            self._save_alerted()

    def _save_alerted(self):
        """Save dedup dict to disk."""
        self.dedup_file.write_text(json.dumps(self.alerted))

    def _is_alerted(self, chain: str, address: str) -> bool:
        """Check if (chain, address) was alerted within TTL."""
        ttl = CONFIG.get('alert_dedup_ttl_seconds', 86400)
        ts = self.alerted.get(f"{chain}:{address}")
        if ts is None:
            return False
        if time.time() - ts >= ttl:
            # Expired — remove and allow re-alert
            del self.alerted[f"{chain}:{address}"]
            self._save_alerted()
            return False
        return True

    def _mark_alerted(self, chain: str, address: str):
        """Mark (chain, address) as alerted now."""
        self.alerted[f"{chain}:{address}"] = time.time()
        self._save_alerted()

    async def start(self):
        """Main loop — scan all chains continuously."""
        self.session = aiohttp.ClientSession()
        log.info("🚀 Starting Fresh Mint Tracker...")

        try:
            while True:
                tasks = []
                for chain, w3 in self.w3_clients.items():
                    tasks.append(self.scan_chain(chain, w3))
                await asyncio.gather(*tasks, return_exceptions=True)
                await asyncio.sleep(CONFIG.get('scan_interval_seconds', 12))
        except KeyboardInterrupt:
            log.info("🛑 Stopping tracker...")
        finally:
            await self.session.close()

    async def scan_chain(self, chain: str, w3: Web3):
        """Scan a single chain for new mints."""
        try:
            latest = await asyncio.to_thread(lambda: w3.eth.block_number)
            from_block = latest - CONFIG.get('blocks_per_scan', 5)

            logs = await asyncio.to_thread(lambda: w3.eth.get_logs({
                'fromBlock': from_block,
                'toBlock': latest,
                'topics': [TRANSFER_TOPIC, ZERO_ADDRESS]
            }))

            # Group by contract
            mints_by_contract = defaultdict(list)
            for log_entry in logs:
                contract_addr = log_entry['address'].lower()

                # Skip blacklisted
                if contract_addr in BLACKLIST:
                    continue

                minter = '0x' + log_entry['topics'][2].hex()[-40:]
                token_id = int(log_entry['topics'][3].hex(), 16) if len(log_entry['topics']) > 3 else 0

                event = MintEvent(
                    contract=contract_addr,
                    minter=minter,
                    token_id=token_id,
                    tx_hash=log_entry['transactionHash'].hex(),
                    block_number=log_entry['blockNumber'],
                    chain=chain
                )
                mints_by_contract[contract_addr].append(event)

            # Process each contract
            for address, mints in mints_by_contract.items():
                await self.process_contract(chain, w3, address, mints)

        except Exception as e:
            if "429" not in str(e):  # Don't spam rate limit errors
                log.debug(f"⚠️ {chain} scan error: {e}")

    async def process_contract(self, chain: str, w3: Web3, address: str, mints: list):
        """Process detected mints for a contract."""
        # Get or create contract info
        if address not in self.contracts[chain]:
            self.contracts[chain][address] = ContractInfo()
        info = self.contracts[chain][address]

        # Update minters
        for m in mints:
            info.minters.add(m.minter)
            info.mint_times.append(m.timestamp)

        # Need minimum minters before processing
        if len(info.minters) < CONFIG['filters']['min_minters']:
            return

        # Fetch contract info if not done yet
        if not info.name:
            await self.fetch_contract_info(chain, w3, address, info)

        # Skip if name still empty (non-standard contract / revert on name())
        if not info.name:
            return

        # Apply filters
        supply = info.max_supply or info.total_supply
        if supply < CONFIG['filters']['min_supply']:
            return
        if supply > MAX_REASONABLE_SUPPLY:
            return

        # Skip fully minted (100%) — no point alerting if nothing left to mint
        if info.max_supply and info.total_supply >= info.max_supply:
            return

        # Skip LP/DeFi names
        name_lower = (info.name or "").lower()
        if any(kw in name_lower for kw in SKIP_NAMES):
            return

        # Get mint price from first tx
        if info.mint_price == 0 and mints:
            try:
                tx = await asyncio.to_thread(lambda: w3.eth.get_transaction(mints[0].tx_hash))
                if tx['value'] > 0:
                    info.mint_price = float(w3.from_wei(tx['value'], 'ether'))
            except:
                pass

        # Check mint price filter
        if info.mint_price > CONFIG['filters']['max_mint_price_eth']:
            return

        # Calculate velocity
        velocity = self.calculate_velocity(info)

        # Score
        info.score = self.calculate_score(info, velocity)

        # Send alert (dedup separately from mint)
        if not self._is_alerted(chain, address):
            now = time.time()
            if now - info.last_alert_time >= CONFIG.get('alert_cooldown_seconds', 300):
                # Score gating — skip alerts below min_score_to_alert
                min_score = CONFIG.get('filters', {}).get('min_score_to_alert', 0)
                if info.score >= min_score:
                    await self.send_alert(chain, address, info, velocity)
                    info.last_alert_time = now
                    self._mark_alerted(chain, address)
                    log.info(f"🚨 Alert: {info.name} on {chain} | {len(info.minters)} minters | score {info.score}")
                else:
                    log.debug(f"⏭️ Skip {info.name}: score {info.score} < {min_score}")

    def calculate_velocity(self, info: ContractInfo) -> str:
        """Calculate mint velocity."""
        now = time.time()
        recent = [t for t in info.mint_times if now - t < 300]  # last 5 min
        older = [t for t in info.mint_times if 300 <= now - t < 600]  # 5-10 min ago

        info.velocity_history.append((now, len(info.minters)))

        if len(recent) > len(older) * 1.5 and len(recent) > 3:
            return "🚀 accelerating"
        elif len(recent) > 2:
            return "📈 active"
        else:
            return "📊 steady"

    def calculate_score(self, info: ContractInfo, velocity: str) -> int:
        """Calculate collection score (0-10)."""
        scoring = CONFIG['scoring']
        score = scoring['base_score']

        supply = info.max_supply or info.total_supply
        if supply >= 1000:
            score += scoring['supply_gte_1000_bonus']
        if len(info.minters) >= 10:
            score += scoring['minters_gte_10_bonus']
        if "accelerating" in velocity:
            score += scoring['velocity_accelerating_bonus']
        if info.is_verified:
            score += scoring['verified_contract_bonus']
        if info.has_socials:
            score += scoring['has_socials_bonus']
        if info.is_multisig:
            score += scoring['multisig_owner_bonus']

        return min(score, 10)

    async def fetch_contract_info(self, chain: str, w3: Web3, address: str, info: ContractInfo):
        """Fetch basic contract info."""
        checksum = Web3.to_checksum_address(address)
        contract = w3.eth.contract(address=checksum, abi=ERC721_ABI)

        for fn, attr in [("name", "name"), ("symbol", "symbol")]:
            try:
                setattr(info, attr, await asyncio.to_thread(getattr(contract.functions, fn)().call))
            except:
                pass

        try:
            info.total_supply = await asyncio.to_thread(contract.functions.totalSupply().call)
        except:
            info.total_supply = len(info.minters)

        try:
            info.max_supply = await asyncio.to_thread(contract.functions.maxSupply().call)
        except:
            info.max_supply = info.total_supply

        try:
            info.owner = await asyncio.to_thread(contract.functions.owner().call)
        except:
            info.owner = ""

        # Proxy check
        for slot in PROXY_SLOTS:
            try:
                impl = await asyncio.to_thread(lambda s=slot: w3.eth.get_storage_at(checksum, s))
                if impl != b'\x00' * 32:
                    info.is_proxy = True
                    break
            except:
                pass

        # Multisig check
        if info.owner:
            try:
                code = await asyncio.to_thread(lambda: w3.eth.get_code(Web3.to_checksum_address(info.owner)))
                info.is_multisig = len(code) > 0
            except:
                pass

        # Explorer verification
        await self.check_verification(chain, address, info)

        # Honeypot test (check if NFT is transferable)
        await self._check_honeypot(chain, w3, address, info)

        # OpenSea socials + floor
        await self._fetch_opensea_info(chain, address, info)

    async def check_verification(self, chain: str, address: str, info: ContractInfo):
        """Check contract verification on explorer. Uses Blockscout (free) then Etherscan V2."""
        # Method 1: Blockscout /addresses/ endpoint (free, no key, handles proxies)
        try:
            blockscout_urls = {
                'ethereum': 'https://eth.blockscout.com',
                'base': 'https://base.blockscout.com',
                'arbitrum': 'https://arbitrum.blockscout.com',
                'optimism': 'https://optimism.blockscout.com',
                'zora': 'https://explorer.zora.energy',
                'avalanche': 'https://glacier-api.avax.network',
                'blast': 'https://blast.blockscout.com',
            }
            base_url = blockscout_urls.get(chain)
            if base_url:
                url = f"{base_url}/api/v2/addresses/{address}"
                async with self.session.get(url, timeout=10) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        info.is_verified = bool(data.get('is_verified'))
                        # Get contract name from implementations (proxy) or direct
                        impls = data.get('implementations', [])
                        if impls and impls[0].get('name'):
                            info.contract_name = impls[0]['name']
                        elif data.get('name'):
                            info.contract_name = data['name']
                        if info.is_verified:
                            return
        except:
            pass

        # Method 2: Etherscan V2 API (needs key)
        api_key = CONFIG.get('explorer_api_keys', {}).get(chain, '')
        if api_key:
            try:
                chain_ids = {'ethereum': 1, 'base': 8453, 'arbitrum': 42161, 'optimism': 10, 'zora': 7777777, 'avalanche': 43114, 'blast': 81457}
                cid = chain_ids.get(chain, 1)
                url = f"https://api.etherscan.io/v2/api?chainid={cid}&module=contract&action=getsourcecode&address={address}&apikey={api_key}"
                async with self.session.get(url, timeout=10) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        if data.get('status') == '1' and data.get('result'):
                            result = data['result'][0]
                            info.is_verified = bool(result.get('SourceCode'))
                            info.contract_name = result.get('ContractName', '')
            except:
                pass

    async def _check_honeypot(self, chain: str, w3: Web3, address: str, info: ContractInfo):
        """Check if NFT is transferable by simulating transferFrom on an existing token."""
        try:
            checksum = Web3.to_checksum_address(address)
            if not info.minters:
                return

            transfer_abi = [
                {"inputs": [{"type": "address"}, {"type": "address"}, {"type": "uint256"}],
                 "name": "transferFrom", "outputs": [], "stateMutability": "nonpayable", "type": "function"},
                {"inputs": [{"type": "uint256"}], "name": "ownerOf",
                 "outputs": [{"type": "address"}], "stateMutability": "view", "type": "function"},
            ]
            contract = w3.eth.contract(address=checksum, abi=transfer_abi)

            # Find a valid token + owner
            owner = None
            token_id = None
            for tid in [1, 0, 2]:
                try:
                    owner = await asyncio.to_thread(contract.functions.ownerOf(tid).call)
                    token_id = tid
                    break
                except:
                    continue

            if not owner or token_id is None:
                return

            # Build calldata manually: transferFrom(address,address,uint256)
            # selector = 0x23b872dd
            owner_padded = owner[2:].lower().zfill(64)
            token_padded = hex(token_id)[2:].zfill(64)
            calldata = '0x23b872dd' + owner_padded + owner_padded + token_padded

            try:
                await asyncio.to_thread(lambda: w3.eth.call({
                    'to': checksum,
                    'data': calldata,
                    'from': owner,
                }))
                info.is_transferable = True
            except Exception as e:
                err = str(e).lower()
                if 'not owner' in err or 'not approved' in err or 'caller is not' in err or 'approval' in err:
                    info.is_transferable = True
                elif 'transfer disabled' in err or 'not transferable' in err or 'soulbound' in err or 'locked' in err or 'non-transferable' in err or 'transfer not allowed' in err or 'transfers disabled' in err or 'cannot transfer' in err or 'transfer blocked' in err:
                    info.is_transferable = False
                    log.info(f"🍯 Honeypot detected: {info.name} — {err[:80]}")
                else:
                    info.is_transferable = True
        except Exception as e:
            log.debug(f"Honeypot check error for {address}: {e}")
            pass

    async def _send_mint_alert(self, chain: str, address: str, info, result: dict):
        """Send Telegram alert when mint succeeds."""
        bot_token = CONFIG['telegram']['bot_token']
        chat_id = CONFIG['telegram']['chat_id']
        if not bot_token or not chat_id:
            return

        explorer = CONFIG['chains'][chain]['explorer']
        tx_hash = result.get('tx_hash', '')
        token_id = result.get('token_id', '?')
        gas_cost = result.get('gas_cost', 0)
        total_cost = result.get('total_cost', 0)
        listed = result.get('action') == 'minted_and_listed'

        msg = (
            f"✅ <b>AUTO-MINT SUCCESS</b>\n\n"
            f"📦 Project: <b>{info.name}</b>\n"
            f"⛓️ Chain: {chain.capitalize()}\n"
            f"🎫 Token ID: #{token_id}\n"
            f"💰 Mint cost: {info.mint_price:.6f} ETH\n"
            f"⛽ Gas: {gas_cost:.6f} ETH\n"
            f"💸 Total: {total_cost:.6f} ETH\n"
        )
        if listed:
            msg += f"📋 Listed on OpenSea ✅\n"
        opensea_chain = CONFIG['chains'][chain]['opensea_chain']
        msg += (
            f"\n🔗 <a href='{explorer}/tx/{tx_hash}'>TX</a> | "
            f"<a href='https://opensea.io/assets/{opensea_chain}/{address}/{token_id}'>OpenSea</a>\n"
            f"📜 <code>{address}</code>"
        )

        try:
            url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
            payload = {"chat_id": chat_id, "text": msg, "parse_mode": "HTML", "disable_web_page_preview": True}
            async with self.session.post(url, json=payload, timeout=10) as resp:
                if resp.status == 200:
                    log.info(f"📨 Mint alert sent: {info.name} #{token_id}")
                else:
                    log.warning(f"Mint alert failed: {resp.status}")
        except Exception as e:
            log.warning(f"Mint alert error: {e}")

    async def send_alert(self, chain: str, address: str, info: ContractInfo, velocity: str):
        """Send detailed Telegram alert."""
        bot_token = CONFIG['telegram']['bot_token']
        chat_id = CONFIG['telegram']['chat_id']
        thread_id = CONFIG['telegram'].get('message_thread_id')

        if not bot_token or not chat_id:
            log.info(f"📢 ALERT (no TG): {info.name} | {chain} | score {info.score}")
            return

        # Deployer info
        deployer_str = await self._get_deployer_info(chain, address)

        # Owner info
        owner_str = self._format_owner(info)

        # Honeypot test
        honeypot_str = "✅ Transferable" if info.is_transferable else "💥 HONEYPOT"

        # ENS identity
        ens_str = await self._get_ens_stats(chain, info)

        # Fetch real deploy timestamp from chain
        if not info.deploy_timestamp:
            info.deploy_timestamp = await self._get_deploy_timestamp(chain, address)

        # Age calculation (uses deploy_timestamp if available)
        age_str = self._calc_age(info)

        # Mint type
        if info.mint_price == 0:
            price_str = "🆓 FREE MINT"
        else:
            price_str = f"💰 {info.mint_price:.10f}".rstrip('0').rstrip('.') + f" {CONFIG['chains'][chain]['symbol']}"

        # Velocity detail
        prev_count = 0
        if info.velocity_history and len(info.velocity_history) >= 2:
            prev_count = info.velocity_history[-2][1] if len(info.velocity_history) >= 2 else 0
        curr_count = len(info.minters)
        velocity_detail = f"{prev_count}→{curr_count} minters ({velocity})"

        # Risk flags
        risk_flags = []
        age_secs = time.time() - info.first_seen
        if age_secs < 3600:
            risk_flags.append("fresh-contract")
        if not info.has_socials:
            risk_flags.append("no-socials")
        info.risk_flags = risk_flags

        supply = info.max_supply or info.total_supply
        explorer = CONFIG['chains'][chain]['explorer']

        # Source/contract name
        source_str = f"Verified ✓ {info.contract_name}" if info.is_verified else "⚠️ Unverified"

        # Verified badge (used in title)
        verified_badge = "✅ VERIFIED" if info.opensea_verified else "⚠️ Unverified-OS"

        # Floor price line (omit if zero)
        floor_str = ""
        if info.opensea_floor and info.opensea_floor > 0:
            floor_str = f"Floor    : {info.opensea_floor:.5f} {CONFIG['chains'][chain]['symbol']}\n"

        # Safety scorecard (5 checks: flags, owner, identity, source, honeypot)
        safe_count = 0
        flags_check = "✅" if not risk_flags else "⚠️"
        owner_check = "✅" if info.is_multisig else "⚠️"
        id_check = "✅" if ("✅" in ens_str or "organic" in ens_str) else "⚠️"
        source_check = "✅" if info.is_verified else "⚠️"
        honeypot_check = "✅" if info.is_transferable else "💥"

        if not risk_flags: safe_count += 1
        if info.is_multisig: safe_count += 1
        if "✅" in ens_str or "organic" in ens_str: safe_count += 1
        if info.is_verified: safe_count += 1
        if info.is_transferable: safe_count += 1

        if safe_count == 5:
            safety_badge = "🟢 LOW RISK"
        elif safe_count >= 3:
            safety_badge = "🟡 MEDIUM RISK"
        else:
            safety_badge = "🔴 HIGH RISK"

        # Compact velocity arrow
        velocity_arrow = "🚀" if "accelerating" in velocity else ("📈" if "active" in velocity else "📊")

        # Chain code (custom shorthand)
        chain_codes = {
            'ethereum': 'ETH',
            'base': 'BASE',
            'arbitrum': 'ARB',
            'optimism': 'OP',
            'zora': 'ZORA',
            'avalanche': 'AVAX',
            'blast': 'BLAST',
        }
        chain_code = chain_codes.get(chain, chain.upper())

        # Build supply detail line
        minted = info.total_supply or 0
        max_sup = info.max_supply or 0
        if max_sup > 0:
            pct = (minted / max_sup * 100) if max_sup > 0 else 0
            supply_line = f"Supply   : {minted:,} / {max_sup:,} minted ({pct:.1f}%)"
        elif minted > 0:
            supply_line = f"Supply   : {minted:,} minted (open)"
        else:
            supply_line = f"Supply   : N/A"

        # Build message — Trader Style (Opsi 3)
        msg = (
            f"🚨 <b>NEW MINT</b> · {chain_code} · {safety_badge}\n\n"
            f"▸ <b>{info.name}</b> (${info.symbol})\n"
            f"▸ Score <b>{info.score}/10</b> · {velocity_arrow} {velocity.split()[-1] if velocity else 'steady'}\n"
            f"▸ {verified_badge}\n\n"
            f"━━━ <b>MINT INFO</b> ━━━\n"
            f"<pre>"
            f"Type     : {price_str}\n"
            f"{supply_line}\n"
            f"Minters  : {curr_count} (10m)\n"
            f"Velocity : {prev_count}→{curr_count}\n"
            f"{floor_str}"
            f"Age      : {age_str}"
            f"</pre>\n"
            f"━━━ <b>SAFETY</b> ━━━\n"
            f"<pre>"
            f"Flags    {flags_check} {', '.join(risk_flags) if risk_flags else 'none'}\n"
            f"Owner    {owner_check} {owner_str}\n"
            f"Source   {source_check} {source_str}\n"
            f"Honeypot {honeypot_check} {'pass' if info.is_transferable else 'FAIL'}\n"
            f"ID       {id_check} {ens_str}"
            f"</pre>\n"
            f"━━━ <b>DEPLOYER</b> ━━━\n"
            f"<code>{deployer_str}</code>\n"
        )

        # Socials line (compact)
        socials_parts = []
        if info.socials_website:
            socials_parts.append(f"🌐 <a href='{info.socials_website}'>Web</a>")
        if info.socials_twitter:
            socials_parts.append(f"𝕏 <a href='https://x.com/{info.socials_twitter}'>@{info.socials_twitter}</a>")
        if socials_parts:
            msg += f"\n🔗 {' · '.join(socials_parts)}\n"

        # Action buttons styled
        msg += (
            f"\n[ <a href='https://opensea.io/assets/{CONFIG['chains'][chain]['opensea_chain']}/{address}'>OPENSEA</a> ] "
            f"[ <a href='{explorer}/address/{address}'>{chain_code} EXPLORER</a> ]\n"
            f"<code>{address}</code>"
        )

        try:
            url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
            payload = {"chat_id": chat_id, "text": msg, "parse_mode": "HTML", "disable_web_page_preview": True}
            if thread_id:
                payload["message_thread_id"] = thread_id
            async with self.session.post(url, json=payload, timeout=10) as resp:
                if resp.status == 200:
                    log.info(f"📨 Telegram alert sent: {info.name}")
                else:
                    body = await resp.text()
                    log.warning(f"Telegram alert failed: {resp.status} — {body[:200]}")
        except Exception as e:
            log.warning(f"Telegram error: {e}")

    async def _fetch_opensea_info(self, chain: str, address: str, info: ContractInfo):
        """Fetch floor price via Alchemy NFT API, socials via Blockscout."""
        # Floor price via Alchemy NFT API (free tier, no extra key needed)
        try:
            rpc_url = CONFIG['chains'][chain].get('rpc', '')
            # Extract Alchemy key from RPC URL
            alchemy_key = rpc_url.split('/')[-1] if 'alchemy.com' in rpc_url else ''
            if alchemy_key:
                # Map chain to Alchemy NFT subdomain
                alchemy_chains = {
                    'ethereum': 'eth-mainnet',
                    'base': 'base-mainnet',
                }
                alchemy_chain = alchemy_chains.get(chain, '')
                if alchemy_chain:
                    floor_url = f"https://{alchemy_chain}.g.alchemy.com/nft/v3/{alchemy_key}/getFloorPrice?contractAddress={address}"
                    async with self.session.get(floor_url, timeout=10) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            os_data = data.get('openSea', {})
                            floor = os_data.get('floorPrice') or 0
                            if floor:
                                info.opensea_floor = float(floor)
                                log.debug(f"Alchemy floor {address[:10]}: {info.opensea_floor}")
                            # Also get collection URL for verified status
                            col_url = os_data.get('collectionUrl', '')
                            if col_url:
                                info.opensea_verified = True  # If OpenSea indexed it, it's at least recognized
                        else:
                            log.debug(f"Alchemy floor {resp.status}: {address[:10]}")
        except Exception as e:
            log.debug(f"Alchemy floor error: {e}")

    async def _get_deploy_timestamp(self, chain: str, contract_address: str) -> int:
        """Get contract deploy timestamp from explorer API."""
        cfg = CONFIG['chains'][chain]
        api_key = CONFIG.get('explorer_api_keys', {}).get(chain, '')

        # Method 1: Etherscan V2 — get creation tx hash, then tx timestamp
        try:
            chain_ids = {'ethereum': 1, 'base': 8453, 'arbitrum': 42161, 'optimism': 10, 'zora': 7777777, 'avalanche': 43114, 'blast': 81457}
            cid = chain_ids.get(chain, 1)
            url = f"https://api.etherscan.io/v2/api?chainid={cid}&module=contract&action=getcontractcreation&contractaddresses={contract_address}"
            if api_key:
                url += f"&apikey={api_key}"
            async with self.session.get(url, timeout=10) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    if data.get('status') == '1' and data.get('result'):
                        tx_hash = data['result'][0].get('txHash', '')
                        if tx_hash:
                            # Get tx timestamp from RPC
                            w3 = self.w3_clients.get(chain)
                            if w3:
                                tx = await asyncio.to_thread(lambda: w3.eth.get_transaction(tx_hash))
                                if tx:
                                    block = await asyncio.to_thread(lambda: w3.eth.get_block(tx['blockNumber']))
                                    if block:
                                        return int(block['timestamp'])
        except:
            pass

        # Method 2: Blockscout — get creation_transaction_hash, then fetch tx timestamp
        try:
            blockscout_urls = {
                'ethereum': 'https://eth.blockscout.com',
                'base': 'https://base.blockscout.com',
                'arbitrum': 'https://arbitrum.blockscout.com',
                'optimism': 'https://optimism.blockscout.com',
                'zora': 'https://explorer.zora.energy',
                'blast': 'https://blast.blockscout.com',
            }
            base_url = blockscout_urls.get(chain)
            if base_url:
                # Get contract info (includes creation_transaction_hash)
                url = f"{base_url}/api/v2/addresses/{contract_address}"
                async with self.session.get(url, timeout=10) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        creation_tx_hash = data.get('creation_transaction_hash')
                        if creation_tx_hash:
                            # Fetch tx details for timestamp
                            tx_url = f"{base_url}/api/v2/transactions/{creation_tx_hash}"
                            async with self.session.get(tx_url, timeout=10) as tx_resp:
                                if tx_resp.status == 200:
                                    tx_data = await tx_resp.json()
                                    creation_ts = tx_data.get('timestamp')
                                    if creation_ts:
                                        from datetime import datetime
                                        dt = datetime.fromisoformat(creation_ts.replace('Z', '+00:00'))
                                        return int(dt.timestamp())
        except:
            pass

        return 0

    async def _get_deployer_info(self, chain: str, contract_address: str) -> str:
        """Get deployer address, age, and tx count.
        Uses multiple methods: Explorer API (with key), then RPC nonce-trace fallback.
        """
        cfg = CONFIG['chains'][chain]
        api_key = CONFIG.get('explorer_api_keys', {}).get(chain, '')

        deployer = ""

        # Method 1: Etherscan V2 API (works best with API key)
        try:
            chain_ids = {'ethereum': 1, 'base': 8453, 'arbitrum': 42161, 'optimism': 10, 'zora': 7777777, 'avalanche': 43114, 'blast': 81457}
            cid = chain_ids.get(chain, 1)
            url = f"https://api.etherscan.io/v2/api?chainid={cid}&module=contract&action=getcontractcreation&contractaddresses={contract_address}"
            if api_key:
                url += f"&apikey={api_key}"
            async with self.session.get(url, timeout=10) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    if data.get('status') == '1' and data.get('result'):
                        deployer = data['result'][0].get('contractCreator', '')
        except:
            pass

        # Method 2: Blockscout API (free, no key, supports factory/CREATE2 deploys)
        if not deployer:
            try:
                blockscout_urls = {
                    'ethereum': 'https://eth.blockscout.com',
                    'base': 'https://base.blockscout.com',
                    'arbitrum': 'https://arbitrum.blockscout.com',
                    'optimism': 'https://optimism.blockscout.com',
                    'zora': 'https://explorer.zora.energy',
                    'avalanche': 'https://glacier-api.avax.network',
                    'blast': 'https://blast.blockscout.com',
                }
                base_url = blockscout_urls.get(chain)
                if base_url:
                    url = f"{base_url}/api/v2/addresses/{contract_address}"
                    async with self.session.get(url, timeout=10) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            creator = data.get('creator_address_hash', '')
                            if creator:
                                deployer = creator
            except:
                pass

        # Method 3: RPC — scan recent blocks for direct deploy (to=None)
        if not deployer:
            try:
                w3 = self.w3_clients.get(chain)
                if w3:
                    checksum = Web3.to_checksum_address(contract_address)
                    latest = await asyncio.to_thread(lambda: w3.eth.block_number)
                    transfer_topic = '0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'
                    zero_topic = '0x' + '0' * 64
                    logs = await asyncio.to_thread(lambda: w3.eth.get_logs({
                        'address': checksum,
                        'fromBlock': max(0, latest - 10000),
                        'toBlock': latest,
                        'topics': [transfer_topic, zero_topic]
                    }))
                    if logs:
                        deploy_block = logs[0]['blockNumber']
                        for blk_num in range(max(0, deploy_block - 5), deploy_block + 1):
                            block = await asyncio.to_thread(lambda b=blk_num: w3.eth.get_block(b, full_transactions=True))
                            for tx in block.get('transactions', []):
                                if tx.get('to') is None:
                                    receipt = await asyncio.to_thread(lambda h=tx['hash']: w3.eth.get_transaction_receipt(h))
                                    if receipt and receipt.get('contractAddress', '').lower() == contract_address.lower():
                                        deployer = tx['from']
                                        break
                            if deployer:
                                break
            except:
                pass

        if not deployer:
            return "Unknown"

        short = f"{deployer[:6]}…{deployer[-4:]}"

        # Get deployer tx count and age
        try:
            w3 = self.w3_clients.get(chain)
            if not w3:
                return short
            tx_count = await asyncio.to_thread(lambda: w3.eth.get_transaction_count(Web3.to_checksum_address(deployer)))

            # Get first tx via explorer API for age
            age_str = ""
            if api_key:
                tx_url = f"{cfg['explorer_api']}?module=account&action=txlist&address={deployer}&startblock=0&endblock=99999999&page=1&offset=1&sort=asc&apikey={api_key}"
                try:
                    async with self.session.get(tx_url, timeout=10) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            if data.get('status') == '1' and data.get('result'):
                                first_ts = int(data['result'][0].get('timeStamp', 0))
                                if first_ts:
                                    age_secs = time.time() - first_ts
                                    age_str = self._format_duration(age_secs)
                except:
                    pass

            # If no age from API, estimate from nonce
            if not age_str:
                if tx_count > 1000:
                    age_str = "veteran"
                elif tx_count > 100:
                    age_str = "active"
                else:
                    age_str = "new"

            fresh_flag = " ⚠️ fresh wallet" if tx_count < 20 else ""
            return f"{short} ({age_str}, {tx_count} tx){fresh_flag}"
        except:
            return short

    def _format_owner(self, info: ContractInfo) -> str:
        """Format owner info."""
        if not info.owner:
            return "Unknown"
        short = f"{info.owner[:6]}…{info.owner[-4:]}"
        if info.is_multisig:
            return f"{short} ✅ multisig/contract"
        else:
            return f"{short} ⚠️ single EOA"

    async def _get_ens_stats(self, chain: str, info: ContractInfo) -> str:
        """Check ENS names among minters."""
        if chain != "ethereum":
            return "N/A (non-ETH chain)"

        try:
            rpc = CONFIG['chains'][chain]['rpc']
            w3 = Web3(Web3.HTTPProvider(rpc))
            ens_count = 0
            sample_ens = ""
            checked = 0

            for minter in list(info.minters)[:10]:
                try:
                    name = await asyncio.to_thread(lambda m=minter: w3.ens.name(Web3.to_checksum_address(m)))
                    if name:
                        ens_count += 1
                        if not sample_ens:
                            sample_ens = name
                    checked += 1
                except:
                    checked += 1

            if checked == 0:
                return "N/A"

            pct = int(ens_count / checked * 100)
            quality = ""
            if pct < 20:
                quality = "⚠️ likely bots"
            elif pct > 50:
                quality = "✅ organic"

            result = f"{ens_count}/{checked} ENS ({pct}%)"
            if quality:
                result += f" {quality}"
            if sample_ens:
                result += f" — {sample_ens}"
            return result
        except:
            return "N/A"

    def _calc_age(self, info: ContractInfo) -> str:
        """Calculate contract age since deploy (on-chain) or first seen (fallback)."""
        if info.deploy_timestamp:
            age_secs = time.time() - info.deploy_timestamp
        else:
            age_secs = time.time() - info.first_seen
        age_str = self._format_duration(age_secs)
        if age_secs < 900:  # < 15 min
            return f"{age_str} 🔥 SUPER FRESH"
        elif age_secs < 3600:  # < 1 hour
            return f"{age_str} 🔥 FRESH"
        else:
            return age_str

    def _format_duration(self, seconds: float) -> str:
        """Format seconds to human readable duration."""
        if seconds < 60:
            return f"{int(seconds)}s"
        elif seconds < 3600:
            return f"{int(seconds / 60)}m"
        elif seconds < 86400:
            h = int(seconds / 3600)
            m = int((seconds % 3600) / 60)
            return f"{h}h{m}m" if m else f"{h}h"
        elif seconds < 2592000:  # < 30 days
            d = int(seconds / 86400)
            return f"{d}d"
        elif seconds < 63072000:  # < 2 years (show in months)
            mo = int(seconds / 2592000)
            return f"{mo}mo"
        else:  # >= 2 years (show years + months)
            y = int(seconds / 31536000)
            mo = int((seconds % 31536000) / 2592000)
            return f"{y}y{mo}mo" if mo else f"{y}y"


if __name__ == "__main__":
    tracker = FreshMintTracker()
    asyncio.run(tracker.start())
