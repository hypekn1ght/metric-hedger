# Metric LP / QFEX hedger

A terminal-managed Python service for Metric v1 equity/stablecoin LPs and matching QFEX equity perpetuals in one cross-margin subaccount. Each ticker gets one rebalance decision per UTC hour. Minute-by-minute monitoring shows LP inventory, perp positions, residual exposure by ticker, shared margin, and combined marked equity.

Both example shadow configurations describe the CRCLB/USDT pool on BNB Chain. Set your wallet address and position salts in a local config before running against your LP.

| Position input | Value |
| --- | --- |
| Metric owner placeholder | `0x0000000000000000000000000000000000000001` |
| Pool | `0xdC2b2F96bC1eb01E7286C688d5354e081AF188C4` |
| Position salt placeholder | `0` |
| Suggested QFEX contract | `CRCL-USD` |

## Try it locally

Python 3.11 or newer. From the extracted directory:

```bash
python3 -m venv .venv
.venv/bin/pip install .
.venv/bin/metric-hedger demo
cp config.multi.example.toml config.local.toml
# Set the LP owner and salts in config.local.toml first.
.venv/bin/metric-hedger --config config.local.toml public
```

`demo` opens the dashboard with simulated CRCL and TSLA positions. Press Ctrl+C to exit. `public` queries BNB Chain for your LP and QFEX for public market data and needs no credentials. It shows the QFEX position as unavailable. Add `--json` after `public` for raw amounts and the sample block. Use `discover OWNER` to list indexed v1 positions on supported chains. Discovery is a setup convenience. The worker reads actual inventory from the chain.

## Run shadow mode on macOS

Keep `mode = "shadow"` and `enable_live_orders = false`. Set an absolute, private `runtime.state_dir`, the QFEX subaccount UUID, and the two credential file paths in your local config. Use a read-only key with positions, orders, and balance access. Store both key files outside the repository with mode `0600`.

Run `.venv/bin/metric-hedger --config config.local.toml run`. In a second Terminal tab, run `.venv/bin/metric-hedger --config config.local.toml dashboard`. Keep the Mac awake while collecting observations. Stop the worker with Ctrl+C.

## Configure multiple assets

Start from `config.multi.example.toml`. Add another `[[assets]]` entry with its QFEX ticker and share conversion, followed by one or more `[[assets.metric]]` entries with the chain, pool, LP owner, salts, and token addresses. Multiple pools for the same stock go under one ticker. Each pool independently passes its price-gap and freshness checks. The worker sums their share equivalents into one target short. Run `discover OWNER` to locate LP details.

The `[qfex]` account and credentials apply to every ticker. `risk.max_portfolio_short_usd` caps the sum of open short notionals when adding exposure. `risk.max_short_usd` and `risk.max_order_usd` apply per ticker by default. The worker sizes sells and reserves collateral using the venue's observed upper price band. It sizes buybacks using the order's limit price. Set ticker-specific limits in an optional `[assets.risk]` table directly after that ticker's `[[assets]]` header. The free-margin floor and reserve fraction apply to the whole account. Review both the per-ticker limits and the shared cap before going live.

The worker submits at most one IOC per ticker each UTC hour, processes buybacks before sells, and reconciles each order before moving on. It reserves shared collateral conservatively across that hour. An ambiguous order pauses submissions for the whole portfolio. A failed LP read skips its ticker and retries on the next sample. To extend a short, the worker needs fresh QFEX books for all existing managed shorts.

Existing single-pool config files still work. With the same state directory and QFEX subaccount, the worker upgrades the SQLite ledger on startup and preserves its history and pending intents. To migrate directly to a multi-asset config, retain the original ticker, conversion, and pool entry including its original salts during the first startup. Stop the old service before upgrading. Use one service instance per subaccount.

## Install the Linux service

On a Linux host with systemd 250 or newer, Python 3.11+, and working time synchronization:

```bash
sudo useradd --system --user-group --shell /usr/sbin/nologin metric-hedger
sudo install -d /opt/metric-hedger/app /etc/metric-hedger
sudo cp -a hedger pyproject.toml /opt/metric-hedger/app/
sudo python3 -m venv /opt/metric-hedger/venv
sudo /opt/metric-hedger/venv/bin/pip install /opt/metric-hedger/app
sudo install -o root -g metric-hedger -m 0640 config.multi.example.toml /etc/metric-hedger/config.toml
sudo install -m 0644 deploy/metric-hedger.service /etc/systemd/system/metric-hedger.service
```

Set `qfex.account_id` to the shared subaccount UUID used by all managed tickers. The sample uses a nil UUID. Keep `mode = "shadow"` for the first run. Create a QFEX key scoped to that subaccount with view orders, positions, and balance permissions. Store it on the Linux host. The following Bash commands prompt without echo.

```bash
sudo install -d -m 0700 /etc/credstore.encrypted
read -rsp 'QFEX public key ' key
printf '\n'
printf '%s' "$key" | sudo systemd-creds encrypt --name=qfex-public-key - /etc/credstore.encrypted/qfex-public-key
unset key
read -rsp 'QFEX secret key ' key
printf '\n'
printf '%s' "$key" | sudo systemd-creds encrypt --name=qfex-secret-key - /etc/credstore.encrypted/qfex-secret-key
unset key
sudo systemd-analyze verify /etc/systemd/system/metric-hedger.service
sudo systemctl daemon-reload
sudo systemctl enable --now metric-hedger
```

For a private RPC, remove `rpc_url` from the TOML and install an encrypted credential named `metric-rpc-url`. Add `LoadCredentialEncrypted=metric-rpc-url` in a service drop-in. For pools using different private RPCs, set `rpc_credential` per pool and load each named credential. The app supports an optional external HTTPS heartbeat receiver and a JSON alert webhook. Install encrypted credentials named `heartbeat-url` and `alert-url` respectively and add corresponding `LoadCredentialEncrypted=` entries in a drop-in. Alerts use a POST body with `event` and `detail`. Configure the external heartbeat monitor to alert on a missing fresh sample. Redundant monitoring requires a separate host or service.

## Operate it

```bash
sudo -u metric-hedger /opt/metric-hedger/venv/bin/metric-hedger dashboard
sudo -u metric-hedger /opt/metric-hedger/venv/bin/metric-hedger dashboard --once
sudo journalctl -u metric-hedger -f
sudo -u metric-hedger /opt/metric-hedger/venv/bin/metric-hedger pause
sudo -u metric-hedger /opt/metric-hedger/venv/bin/metric-hedger resume
```

The full dashboard shows each pool and per-ticker exposure. Short terminal windows show a compact overview. Use `dashboard --once` for the full view in scrollback. The pause survives restarts and keeps monitoring active. It stops new orders. Resolve any in-flight orders through QFEX. Pausing does not unwind either leg. Pause before adding a new salt, withdrawing LP inventory to a wallet, or trading manually. When exiting, reduce the short as you sell the withdrawn stock tokens. The worker tracks the configured LPs. Wallet balances are outside its exposure calculation.

The dashboard's LP value uses Metric's marginal liquidation-side quote and the configured USD value of the stablecoin. It is an estimate before size-dependent exit slippage. Set the optional `runtime.net_capital_usd` to combined net cash contributed to the LP and QFEX to show a marked P&L estimate. Adjust it for external contributions or distributions. Points are excluded. QFEX account equity already reflects the venue's account P&L. The worker records the QFEX net funding field at each sample.

## Enable orders after a shadow run

1. Check the authenticated dashboard against QFEX and verify the listed subaccount holds the configured equity shorts in cross margin. Compare each LP inventory against Metric. You can enter the initial shorts manually before enabling automated orders. Confirm the issuer share conversion and QFEX contract units. The CRCLB setup reads `uiMultiplier()` from the token at the same block as the LP simulation. Check the pair and basis around relevant market sessions.
2. Review each risk limit against your collateral and maximum acceptable loss. The configured limits are illustrative. The order cap also controls how quickly an initially unhedged position can reach its target. A conservative extra margin reservation applies before opening or extending the short. Check fees, funding, and trade size before scaling.
3. Set `mapping_verified = true` in every Metric pool entry. Replace the credentials with an account-scoped key that also has Execute orders. In the runtime section set `mode = "live"` and `enable_live_orders = true`, then restart the service. It can evaluate the current hourly slot as soon as a fresh sample is available. Each ticker retains its existing decision, if any, for that slot.

The worker sends price-capped IOC orders. Buybacks use reduce-only. A stale sample is retried within the hour. The worker checks the subaccount again immediately before sending and skips the order if positions, margin, or pending orders invalidate the plan. A client order ID and intent are committed before sending. On restart, the process checks QFEX history and position before it can submit again. For an unresolved order, inspect the client ID in QFEX and preserve the SQLite ledger. A missing history row alone cannot establish that an order was never received.

## Run the capped production pilot

The explicit `pilot` command places real orders in the configured QFEX subaccount. Use a funded, flat, dedicated subaccount and a CRCL-only shadow config with existing trade-enabled credentials. Assign a private directory for pilot receipts, separate from the shadow ledger. The command attempts one 0.1-unit fill-or-kill short and immediately works a reduce-only buyback after the opening is confirmed. Each leg is capped at 10 USDC including a fee reserve. When a buyback expires unfilled, the pilot checks the saved order and retries from a fresh book. Rerun with the same state directory to reconcile or resume the existing pilot.

```bash
.venv/bin/metric-hedger --config config.local.toml pilot --state-dir "$PWD/.pilot-state"
```

Run the test suite with `python -m unittest discover -s tests -v`. The market integration expects the published QFEX 2026-10-29 REST contract and private order-entry WebSocket. Each ticker supports one or more Metric pools in the supported chains and one QFEX USD equity perpetual.

[Metric contract addresses](https://docs.metric.xyz/reference/contract-addresses) · [QFEX API](https://docs.qfex.com/api-reference/introduction) · [QFEX credentials](https://docs.qfex.com/api-reference/api-keys) · [bStocks corporate actions](https://www.binance.com/en-KZ/support/faq/detail/f0c03cd6509a4085b4cce1636f16be38)
