# Configuration & System Properties

The MCT Trading Bot is highly configurable through a combination of environment variables, CLI arguments, and YAML
configuration files.

## System Properties

### Core Configuration

These properties control the fundamental behavior of the bot, runtime modes, and external connectivity.

| Property       | CLI Argument               | Env Variable               | Description                                          | Default          |
|----------------|----------------------------|----------------------------|------------------------------------------------------|------------------|
| Environment    | -                          | `APP_ENV`                  | Environment mode (`staging`, `production`)           | -                |
| Assets Config  | `--assets-conf`            | -                          | Path to the `trading-config.yaml` configuration file | Required         |
| Simulated Mode | `--simulated`              | -                          | Enable in-memory order execution (paper trading)     | `false`          |
| Headless Mode  | `--headless`               | -                          | Run without interactive/UI processes                 | `false`          |
| API Host       | `--api-host` / `--host`    | `HOST` / `API_HOST`        | Host interface for the REST API server to bind to    | `0.0.0.0`        |
| API Port       | `--api-port` / `--port`    | `PORT` / `API_PORT`        | Port for the REST API server to listen on            | `8000`           |
| Database Host  | -                          | `DATABASE_CONNECTION_HOST` | Host and port for PostgreSQL connection              | `localhost:5432` |
| Postgres User  | -                          | `POSTGRES_USER`            | Database username                                    | `postgres`       |
| Postgres DB    | -                          | `POSTGRES_DATABASE`        | Database name                                        | `trading_bot`    |
| Log Directory  | -                          | `LOG_DIR`                  | Destination folder for log files                     | `.`              |
| Log Level      | -                          | `LOG_LEVEL`                | Logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`)  | Env-dependent    |
| Tenant User ID | -                          | `TENANT_USER_ID`           | Tenant identifier for multi-tenant RLS isolation     | `default`        |
| Credential Key | -                          | `CREDENTIAL_ENCRYPTION_KEY` | Fernet key/passphrase encrypting DB exchange secrets | Auto-generated locally |

### Exchange & CCXT Credentials

Exchange API credentials are primarily configured in the UI (**Settings -> Exchanges**), encrypted at rest in PostgreSQL (`exchange_credentials`, tenant-scoped by `user_id` with Row-Level Security), and hot-reloaded at runtime without restarting the bot. Supported providers include crypto exchanges (`CRYPTO_DOT_COM`, `REVOLUT_X` with native Ed25519 PEM authentication, `CCXT_BINANCE`, `CCXT_KRAKEN`, `CCXT_COINBASE`, `CCXT_BYBIT`, and `CCXT_KUCOIN`) and TradFi/multi-asset brokerage (`ALPACA`, supporting US equities, ETFs, and crypto via paper or live trading modes and historical bars for backtesting). For `REVOLUT_X`, live `tickers` stream over `wss://revx.revolut.com/api/ws/1.0` when the API key includes the `ws.md.read` scope (falling back automatically to REST polling when unauthenticated or lacking `ws.md.read`), while candles, balances, and order updates use native REST polling.

Environment variables with nested delimiters (`__`) serve as an optional fallback when no database record exists for a provider:

```env
# Crypto.com Native
CRYPTO_DOT_COM__API_KEY=your_api_key
CRYPTO_DOT_COM__SECRET_KEY=your_secret_key

# CCXT Providers
CCXT_PROVIDERS__BINANCE__API_KEY=your_binance_key
CCXT_PROVIDERS__BINANCE__SECRET_KEY=your_binance_secret
CCXT_PROVIDERS__KRAKEN__API_KEY=your_kraken_key
CCXT_PROVIDERS__KRAKEN__SECRET_KEY=your_kraken_secret
CCXT_PROVIDERS__COINBASE__API_KEY=your_coinbase_key
CCXT_PROVIDERS__COINBASE__SECRET_KEY=your_coinbase_secret

# Revolut X (Native Ed25519)
REVOLUT_X__API_KEY=your_64_char_api_key
REVOLUT_X__SECRET_KEY_PATH=/path/to/revolutx_ed25519_private.pem
REVOLUT_X__REGION=EEA

# Alpaca Markets (Native TradFi: US equities, ETFs, and crypto)
ALPACA__API_KEY=your_alpaca_api_key_id
ALPACA__SECRET_KEY=your_alpaca_api_secret_key
ALPACA__TRADING_MODE=paper
ALPACA__DATA_FEED=iex
ALPACA__EXTENDED_HOURS=false
```

#### Encryption Key Management (`CREDENTIAL_ENCRYPTION_KEY`)

Stored secrets (`api_key`, `secret_key`) are encrypted with `CredentialCipher` (Fernet symmetric encryption, prefixed with `enc:v1:`). Keeping `CREDENTIAL_ENCRYPTION_KEY` consistent across restarts and redeploys ensures persisted exchange credentials and historical state remain decryptable and recoverable:

- **Local setup**: `scripts/setup.sh`, `scripts/setup.ps1`, and `install.sh` automatically generate a 32-byte URL-safe base64 Fernet key into `.env` on first run and preserve it on subsequent runs.
- **Cloud deployments (per-`TENANT_USER_ID` secret injection)**: Provision one persistent key per `TENANT_USER_ID` in your cloud secret store (create once, never overwrite on redeploy) and inject it into the container environment as `CREDENTIAL_ENCRYPTION_KEY`. `deploy/cloud-entrypoint.sh` fails fast if `CREDENTIAL_ENCRYPTION_KEY` is missing (unless `ALLOW_UNENCRYPTED_CREDENTIALS=true` is explicitly set for non-production):
  - **AWS SSM Parameter Store**: Store as a `SecureString` at `/mct/tenants/${TENANT_USER_ID}/credential_encryption_key` and bind it via ECS Task Definition `secrets[].valueFrom` or App Runner `RuntimeEnvironmentSecrets`.
    ```bash
    PARAM_NAME="/mct/tenants/${TENANT_USER_ID}/credential_encryption_key"
    if ! aws ssm get-parameter --name "${PARAM_NAME}" >/dev/null 2>&1; then
      KEY=$(python3 -c "import base64, secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())")
      aws ssm put-parameter --name "${PARAM_NAME}" --type SecureString --value "${KEY}"
    fi
    ```
  - **GCP Secret Manager**: Store as `mct-tenant-<sanitized_user_id>-credential-encryption-key` (labeled `tenant_user_id=${TENANT_USER_ID}`) and mount it on Cloud Run with `--set-secrets=CREDENTIAL_ENCRYPTION_KEY=<secret_name>:latest`.
    ```bash
    SAFE_TENANT=$(echo "${TENANT_USER_ID}" | tr -c 'a-zA-Z0-9_-' '-')
    SECRET_NAME="mct-tenant-${SAFE_TENANT}-credential-encryption-key"
    if ! gcloud secrets describe "${SECRET_NAME}" >/dev/null 2>&1; then
      gcloud secrets create "${SECRET_NAME}" --replication-policy=automatic --labels="tenant_user_id=${SAFE_TENANT}"
      python3 -c "import base64, secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(), end='')" | \
        gcloud secrets versions add "${SECRET_NAME}" --data-file=-
    fi
    ```
  - **Key rotation readiness**: Ciphertext values are tagged with `enc:v1:`, allowing seamless future `MultiFernet` rotation if a previous-key list is introduced.

#### Demo Account Seeding Secrets (GCP Secret Manager & AWS SSM)

When `--seed-demo-data=true` is enabled (requires `--simulated=true`), `DemoDataSeeder` resolves Gemini and exchange credentials via `CloudSecretResolver` (supporting `SECRET_PROVIDER=gcp|aws_ssm|env|auto`) and persists encrypted exchange credentials plus an active Gemini model with a protective token budget on every boot:

- **GCP Secret Manager** (requires `GCP_PROJECT_ID` / `GOOGLE_CLOUD_PROJECT` and ADC credentials via Cloud Run service account or `gcloud auth application-default login`):
  ```bash
  SAFE_TENANT=$(echo "${TENANT_USER_ID:-default}" | tr -c 'a-zA-Z0-9_-' '-')
  # Gemini API key
  printf '%s' "${GEMINI_API_KEY}" | \
    gcloud secrets create "mct-tenant-${SAFE_TENANT}-gemini-api-key" --data-file=- --replication-policy=automatic
  # Exchange JSON bundle (preferred)
  printf '{"api_key":"%s","secret_key":"%s"}' "${CRYPTO_API_KEY}" "${CRYPTO_SECRET_KEY}" | \
    gcloud secrets create "mct-tenant-${SAFE_TENANT}-exchange-crypto-dot-com" --data-file=- --replication-policy=automatic
  ```
- **AWS SSM Parameter Store** (requires `boto3` and `AWS_REGION`):
  ```bash
  aws ssm put-parameter --name "/mct/tenants/${TENANT_USER_ID:-default}/gemini_api_key" --type SecureString --value "${GEMINI_API_KEY}"
  aws ssm put-parameter --name "/mct/tenants/${TENANT_USER_ID:-default}/exchanges/crypto-dot-com" --type SecureString \
    --value '{"api_key":"...","secret_key":"..."}'
  ```
- **Optional overrides**: Set `DEMO_GEMINI_API_KEY_SECRET` (supports `gcp-sm://`, `aws-ssm://`, or `env://` URIs), `DEMO_LLM_MODEL_ID` (default `gemini-3-flash`), `DEMO_LLM_DAILY_COST_LIMIT` (default `2.00`), and `DEMO_LLM_MONTHLY_COST_LIMIT` (default `25.00`).
- **Multi-tenant note**: When `TENANT_USER_ID` is non-default, demo research IDs and VCS metadata are namespaced per tenant to avoid key collisions; however, `llm_credentials` active-model uniqueness is database-global, so separate tenant databases are still recommended for full isolation.

### Backtest Configuration

These properties control historical simulation and market friction modeling:

| Property        | CLI Argument            | Description                                      | Default   |
|-----------------|-------------------------|--------------------------------------------------|-----------|
| Backtest Mode   | `--backtest-mode`       | Enable historical data simulation                | `false`   |
| Backtest Source | `--backtest-source`     | Path to historical CSV / recorded audit data     | -         |
| Initial Balance | -                       | Starting quote currency balance                  | `10000.0` |
| Tick Delay      | -                       | Artificial delay between backtest ticks (sec)    | `0.0`     |
| Latency         | `--backtest-latency-ms` | Simulated execution latency in milliseconds      | `500.0`   |
| Slippage        | `--backtest-slippage-ticks` | Simulated slippage in exchange tick units    | `2`       |
| Fee Rate        | `--backtest-fee-rate`   | Fee rate as decimal (e.g. `0.001` = 0.1%)        | `0.001`   |

---

## Asset Configuration (trading-config.yaml)

The `trading-config.yaml` file defines which assets the bot should trade and their specific parameters.

### Consensus Settings

Each asset carries its **own** consensus thresholds that control how many strategy votes are
required before that asset trades. Consensus is evaluated separately per asset (and per
action), so assets never share votes or thresholds.

`consensus` is a **required** per-asset block — there is no global default. An asset that
omits `consensus` has no threshold and will never reach quorum.

Quorum is satisfied when:

$$\text{true\_count} \ge \text{factor} \times (\text{total} - \text{true\_count})$$

| Field  | Description                                                          | Recommended |
|:-------|:---------------------------------------------------------------------|:------------|
| `buy`  | Consensus factor for BUY actions (True/False ratio). Required, no default. | `0.5 - 2.0` |
| `sell` | Consensus factor for SELL actions (True/False ratio). Required, no default. | `0.5 - 2.0` |

#### Common Consensus Configurations

##### 1. Single Strategy (1-of-1 Consensus)
Add 1 strategy and configure `1.0` consensus. The strategy executes whenever its condition evaluates to `True`.

```yaml
assets:
  - name: "Bitcoin (Single Strategy)"
    base_ticker_symbol: "BTC"
    quote_ticker_symbol: "USD"
    # ...
    strategies:
      - name: "RsiOversoldBuy"
        type: "DYNAMIC"
        action: "BUY"
        expression: "rsi(14) < 25"
      - name: "RsiOverboughtSell"
        type: "DYNAMIC"
        action: "SELL"
        expression: "rsi(14) > 75"
    consensus:
      buy: 1.0
      sell: 1.0
```

##### 2. Multi Strategy (1-of-2 Consensus — Trade on Each Strategy)
Add 2 strategies and configure `0.5` consensus (or any factor $\le 1.0$). Quorum is reached when **any** strategy signals `True` ($1 \ge 0.5 \times 1$).

```yaml
assets:
  - name: "Ethereum (Trade On Any Strategy)"
    base_ticker_symbol: "ETH"
    quote_ticker_symbol: "USD"
    # ...
    strategies:
      - name: "RsiOversoldBuy"
        type: "DYNAMIC"
        action: "BUY"
        expression: "rsi(14) < 25"
      - name: "BreakoutBuy"
        type: "DYNAMIC"
        action: "BUY"
        expression: "close > sma(50) and volume > 50"
      - name: "RsiOverboughtSell"
        type: "DYNAMIC"
        action: "SELL"
    consensus:
      buy: 0.5
      sell: 0.5
```

##### 3. Multi Strategy (2-of-2 Consensus — Trade on Quorum of Strategies)
Add 2 strategies and configure `1.3` consensus (or any factor $> 1.0$). Quorum requires **both** strategies to agree ($2 \ge 1.3 \times 0$). A single vote will fail quorum ($1 < 1.3 \times 1$).

```yaml
assets:
  - name: "Solana (Strict Quorum Agreement)"
    base_ticker_symbol: "SOL"
    quote_ticker_symbol: "USD"
    # ...
    strategies:
      - name: "HammerAccumulationStrategy"
        type: "STATIC"
        class_name: "HammerAccumulationStrategy"
        action: "BUY"
      - name: "RsiOversoldBuy"
        type: "DYNAMIC"
        action: "BUY"
        expression: "rsi(14) < 30"
      - name: "RsiOverboughtSell"
        type: "DYNAMIC"
        action: "SELL"
    consensus:
      buy: 1.3
      sell: 0.5
```

### Strategies

Strategies are defined **per asset** and vote for a single direction. Each asset declares
its strategies explicitly in its `strategies` list — there are no global strategies and no
implicit inheritance. A strategy entry distinguishes how it is implemented from the
direction it votes for:

| Field        | Description                                                            |
|:-------------|:-----------------------------------------------------------------------|
| `name`       | Identifier of the strategy (must be unique per asset). For `STATIC` entries it defaults to `class_name`. |
| `type`       | How the strategy is implemented: `STATIC` (built-in Python class) or `DYNAMIC` (evaluated expression). |
| `class_name` | For `STATIC` strategies: the built-in Python class to instantiate. `DYNAMIC` entries must not define it. |
| `action`     | Direction the strategy votes for: `BUY` or `SELL`.                     |
| `expression` | For `DYNAMIC` strategies: evaluated against the market/position/indicator context. `True` means the strategy votes in its direction. |
| `enabled`    | Whether the strategy participates in the consensus calculation. Default: `true`. |

An entry can be either:

- **Inline definition** — the strategy is declared fully on the asset. A `DYNAMIC` entry
  provides the `expression` (validated at config load and evaluated deterministically with
  the same `ExpressionParser` used for `dynamic_quantity` — no arbitrary Python is
  executed); a `STATIC` entry just names the built-in class via `class_name`. Facts not
  given inline (an expression template or its `action`) are completed from `strategies.yaml`.
- **Predefined reference** — `name` + `type`, plus whatever it needs: built-in `STATIC`
  classes need no `action` (it comes from the class), `DYNAMIC` entries take the
  `expression`/`action` from `strategies.yaml`. When either axis is ambiguous at load time,
  configuration fails with a clear error.

`action` for `STATIC` strategies cannot disagree with the built-in class vote; `DYNAMIC`
strategies without an `expression` must have a matching registry template.

Available variables in the expression context: `close`, `high`, `low`, `volume`, `range`,
`range_pct`, `position_qty`, `avg_entry`, `pnl`, `exit_qty`, `avg_exit_price`,
`realized_pnl`. Available functions: `min`, `max`, `avg`, `sma(n)`, `ema(n)`, `rsi(n)`.

```yaml
assets:
  - name: "Bitcoin (Crypto.com)"
    base_ticker_symbol: "BTC"
    quote_ticker_symbol: "USD"
    # ...
    strategies:
      - name: "HammerAccumulationStrategy"  # built-in static strategy
        type: "STATIC"
        class_name: "HammerAccumulationStrategy"
      - name: "RsiOversoldBuy"              # inline DYNAMIC definition (overrides the registry for BTC)
        type: "DYNAMIC"
        action: "BUY"
        expression: "rsi(14) < 20"
      - name: "RsiOverboughtSell"           # reference: expression/action taken from strategies.yaml
        type: "DYNAMIC"
        action: "SELL"
      - name: "BreakoutBuy"                 # asset-specific strategy
        type: "DYNAMIC"
        action: "BUY"
        expression: "close > sma(50) and range_pct > 0.03"
  - name: "Doge (Crypto.com)"
    base_ticker_symbol: "DOGE"
    quote_ticker_symbol: "USD"
    # ...
    strategies:
      - name: "RsiOversoldBuy"              # reference
        type: "DYNAMIC"
      - name: "TrendFollowingBuy"
        type: "DYNAMIC"
        enabled: false                      # listed but disabled for DOGE
```

Because strategies are explicit per asset, an asset that declares **no** strategies has no
voting strategies and will not trade (an empty consensus bucket yields no quorum). The
`StrategyResolver` is pure configuration logic: given an asset and the registry it always
produces the same effective strategy list and never evaluates expressions or reads market
data. Evaluation happens later in the `ExpressionStrategy`; voting stays with the
`ConsensusManager`.

### Predefined strategies (`strategies.yaml`)

Reusable strategy definitions live in a separate registry file, `strategies.yaml`, loaded by
`StrategiesConfig` from its default location. Assets reference registry
entries by name.
Registry entries describe either **built-in static strategies** (Python classes such as
`HammerAccumulationStrategy`, declared with `type: STATIC` + `class_name`) or **expression
templates** (`type: DYNAMIC` + `action` + `expression`). The shipped default file declares
the built-in statics.

```yaml
strategies:
  - name: "HammerAccumulationStrategy"   # built-in static strategy
    type: "STATIC"
    class_name: "HammerAccumulationStrategy"
    action: "BUY"
  - name: "ShootingStarSellStrategy"     # built-in static strategy
    type: "STATIC"
    class_name: "ShootingStarSellStrategy"
    action: "SELL"
  - name: "RsiOversoldBuy"               # reusable expression template
    type: "DYNAMIC"
    action: "BUY"
    expression: "rsi(14) < 25"
  - name: "RsiOverboughtSell"
    type: "DYNAMIC"
    action: "SELL"
    expression: "rsi(14) > 78 and position_qty > 0"
```

Resolution follows the entry's declared `type`:

- `STATIC` — the built-in strategy class named by `class_name` is found and instantiated;
  the asset's `action`, if given, must match the class's vote.
- `DYNAMIC` — an inline `expression` wins; otherwise the `strategies.yaml` template for that
  name supplies the `expression` (and `action` if the asset omitted it). Missing
  expression/action on both sides fails configuration with a clear error.

The registry is not modified by the configuration agent; assets opt in explicitly.

### Consensus debug logging

Every consensus decision logs one INFO line naming each registered strategy and its vote,
e.g.:

```
Consensus [BTC_USD BUY]: HammerAccumulationStrategy=True, RsiOversoldBuy=False -> Quorum=False (1/2)
```

`true` votes are counted against the consensus factor (`buy`/`sell`); the trailing `(True/Total)`
summarizes the raw votes for quick debugging.

For more details on strategy-specific configuration, refer to the [Core Concepts](concepts.md) documentation.

---

## LLM Configuration (`src/configuration/llm.yaml`)

LLM settings live in their own file because they describe **infrastructure**, not trading
behavior. Unlike `trading-config.yaml`, this file is **never modified by the configuration
agent**; changing models or providers is a deployment concern.

### Schedule

| Field      | Description                                       | Default                |
|:-----------|:--------------------------------------------------|:-----------------------|
| `schedule` | How often the LLM analysis scheduler runs.        | `2` (every hour)       |

Values follow the asset schedule enum: `0`=second, `1`=minute, `2`=hour, `3`=day, `4`=week, `5`=month.

### Models

`models` is a list of one or more provider connections. Each entry:

| Field          | Description                                                        |
|:---------------|:-------------------------------------------------------------------|
| `name`         | Logical name used to select the model (e.g. `"default"`).          |
| `provider`     | `ollama`, `deepseek`, `gemini`, or `groq`.                         |
| `model_name`   | Provider-specific model identifier.                                |
| `api_base_url` | Endpoint override; unset uses the provider's default.              |
| `temperature`  | Sampling temperature (default `0.0`).                              |
| `timeout`      | Request timeout in seconds (default unset).                        |
| `keep_alive`   | Keep-alive window for local Ollama models.                         |
| `capabilities` | List of `tools`, `reasoning`, `vision`.                            |
| `roles`        | Reserved for future use; not supported yet.                        |
| `api_key_env`  | Env var holding the API key; unset uses provider-specific env var. |
| `default`      | `true` selects this model when no name is given.                   |

```yaml
schedule: 2
models:
  - name: "default"
    provider: "groq"
    model_name: "openai/gpt-oss-120b"
    temperature: 0.1
    timeout: 120
    capabilities: ["tools", "reasoning"]
    default: true
```

### API keys

Keys are never stored in YAML. Cloud providers resolve their key from an environment
variable: by default `LLM_PROVIDER__<PROVIDER>__API_KEY`, falling back to
`<PROVIDER>_API_KEY` (e.g. `DEEPSEEK_API_KEY`). Set `api_key_env` per model to point at a
custom variable instead.

---

## REST API & WebSocket Endpoints

For the full catalog of REST endpoints, WebSocket streaming channels, and JSON payload contracts, see the dedicated [REST API & WebSocket Reference](api.md).
