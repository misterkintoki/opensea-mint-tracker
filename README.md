# NFT Mint Tracker Alert

Real-time NFT mint tracker that monitors new mints on OpenSea-supported chains and sends alerts to Telegram.

## Features

- Multi-chain support (Ethereum, Base, Arbitrum, Optimism, Zora, Avalanche, Blast)
- Real-time block scanning for mint transactions
- Scoring system to filter quality mints
- Telegram alerts with detailed mint info (supply, minters, velocity, risk flags)
- Deduplication and cooldown to avoid spam
- Blacklist support

## Setup

1. Clone the repo
2. Install dependencies:
   ```bash
   pip install requests python-dotenv web3
   ```
3. Copy config:
   ```bash
   cp tracker_config.example.json tracker_config.json
   ```
4. Edit `tracker_config.json` with your:
   - Telegram bot token and chat ID
   - RPC endpoints (Alchemy/Infura/public)
   - Explorer API keys (optional)

5. Run:
   ```bash
   python3 tracker_alert.py
   ```

## Configuration

See `tracker_config.example.json` for all options. Key settings:

- **filters**: min/max supply, min minters, max mint price
- **scoring**: point system for alert quality (verified contract, socials, ENS holders, etc.)
- **chains**: enable/disable per chain

## Running as a service (PM2)

```bash
pm2 start tracker_alert.py --name mint-tracker-alert --interpreter python3
pm2 save
```
