# Introduction

## Motivation

The intent of MCT is to provide a modular trading architecture that combines clean engineering practices with financial
domain logic. It aims to create a flexible environment where developers and traders can collaborate, experiment, and
extend trading strategies with clarity and minimal complexity.

## Core Features (Currently Supported)

### Multi-Asset Support & Scheduling
Trade and manage multiple assets concurrently across supported exchanges. Each asset operates on an independent cadence (from seconds to minutes, hours, or days).

### Dynamic Position Sizing
Calculate dynamic order quantities using spreadsheet-style mathematical expressions. Real-time context exposes technical indicators (`rsi`, `sma`, `ema`), account equity, balance, unrealized PnL, volatility range, and strategy confidence directly in the expression.

### Byzantine Fault Tolerant (BFT) Consensus
A multi-strategy decision engine enabling cooperative trading decisions:
- **Single Strategy (1-of-1)**: Direct execution from an individual strategy rule.
- **Multi Strategy (1-of-2 — OR logic)**: Trade independently whenever *any* strategy triggers.
- **Multi Strategy (2-of-2 — Quorum logic)**: Trade strictly when *all* strategies reach consensus agreement.

### AI Agent & LangGraph Workflows
An intelligent multi-agent conversational assistant powered by LangGraph with modular subgraphs:
- **Router Graph**: Routes intents (configuration, backtest, analytics, account queries).
- **Configuration Graph**: Proposes strategy changes, runs safety validations, computes diffs, and manages human-in-the-loop approval.
- **Backtest Graph**: Runs historical simulations, sweeps parameters, and summarizes risk/return metrics.
- **Performance Analytics Graph**: Analyzes trade distributions, win rates, and order latencies.
- **Trading Oracle**: Generates automated market summaries and performance insights.
- **Multi-Model Support**: Integrated with Groq, Google Gemini, DeepSeek, and Ollama.

### Autonomous Agent Automation & Monitoring
- **Starvation Watchdog**: Background monitor that tracks per-asset activity (market data, strategy evaluation, signals, orders, executions) and emits `TradingActivityAnomalyDetectedEvent` when an asset goes silent beyond its schedule-derived threshold.
- **Event-Driven Architecture**: The server is transport-only; an `AutomationController` on a dedicated worker queue owns action planning, approvals, and anomaly investigation, communicating with the server purely via events.
- **Safety Classification**: Autonomous actions are gated by `ActionSafetyClass` (informational / diagnostic / proposal / state-changing / trading-control); state-changing and trading-control are prohibited for autonomous monitors by default.
- **Asynchronous Approvals**: Decisions return `202 Accepted`; the commit hash or structured error code is streamed back over WebSocket.
- **Live Drift Detection**: `BacktestDriftDetector` compares live journal fills against a backtest replay to flag execution drift.

### High-Fidelity Backtesting & Simulation
- **Multi-Asset Simulation**: Independent virtual clocks (`BacktestClock`) simulating realistic multi-market conditions.
- **Execution Friction Modeling**: Configurable order latency (`--backtest-latency-ms`), tick slippage (`--backtest-slippage-ticks`), and exchange fee rates (`--backtest-fee-rate`).
- **Drift Detection**: Automatic detection of market regime drift and strategy decay.
- **Isolated DB**: Uses an in-memory `NoopDatabaseManager` to prevent polluting live trade records during backtests.
- **Deterministic Replay**: Replay recorded live ticks (`MarketDataRecorder`) or historical CSV data.

### REST API & Real-Time WebSockets Server
FastAPI-powered backend offering:
- **Chat Streaming**: SSE `/api/v1/chat` endpoint for live conversational trading assistance.
- **Order Analytics**: Heatmaps (`/api/v1/heatmap/orders/...`), daily breakdowns, and execution latency analysis.
- **Proposal Lifecycle**: Endpoints to review, approve, or reject AI configuration proposals.
- **Live WebSocket Streaming**: Stream application and trade logs via `/api/v1/logs/ws`.

### Strategy Promotion Pipeline
A multi-stage, guarded pipeline for validating new or adjusted strategy configurations against historical market simulations before promoting them into active live execution. Evaluates Sharpe ratios, drawdowns, win-rates, and execution drift.

### Observability & Runtime Metrics
- Process telemetry (CPU and memory usage collectors).
- Exchange connectivity and WebSocket error monitoring.
- Order lifecycle metrics tracking time-to-fill, fill prices, and slippage.
- Automated data retention enforcement (`RetentionManager`).

### Configuration Version Control (VCS)
Git-like content-addressable history tracking for all configuration changes with instant rollback and audit logging.

### Supported Exchanges
- [Crypto.com Exchange](https://crypto.com/exchange)
- [Revolut X](https://www.revolut.com/revolut-x/) (native Ed25519 REST & WebSocket)
- CCXT-compatible exchanges (e.g. Binance)
- In-memory Simulated Client for paper trading and backtesting

---

## Documentation Links

- [Documentation Hub](README.md)
- [Installation Guide](installation.md)
- [Core Concepts](concepts.md)
- [Strategy Promotion](strategy-promotion.md)
- [REST API Reference](api.md)

---

## Join the Community

Interested in contributing or learning more? Join us on [Discord](https://discord.gg/vZh8w3Sz)!

