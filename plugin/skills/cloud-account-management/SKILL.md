---
name: cloud-account-management
description: "Manage Kaggle and Colab accounts through one provider-aware workflow: list, authenticate, select, rename and remove saved accounts without sharing credentials or changing parallel experiments' identities. Colab uses its CLI, not an MCP provider."
---

# Cloud accounts

Identify the provider before changing an account. Kaggle usernames and Colab Google identities are separate; matching aliases do not make them one identity. Reuse each provider's existing credential store and show the provider identity before the stored alias. Never print tokens or ADC content.

The unified CLI is `relax-agent accounts --provider kaggle|colab <action>`. On an older installed runtime without that route, use its existing provider CLI:

- Kaggle: `kaggle-cli accounts`, `kaggle-cli login`, `kaggle-cli use NAME`, or the existing `kaggle_accounts` tool with `action=list|add|use|rename|remove`.
- Colab: `kaggle-cli colab accounts list`, `accounts add NAME`, `accounts auth NAME`, `accounts verify NAME`, `accounts rename OLD NEW`, or `accounts remove NAME`. Keep the saved account, credential and session configuration when upgrading the official CLI in its existing environment.

For a rename, use the supplied old and new alias directly; no visualizer is needed. Kaggle's tool takes `name` and `new_name`; the unified CLI takes `rename OLD NEW`. Colab follows its existing identity and active-claim checks. A rename does not merge credential stores or grant access to another account.

For every parallel experiment, pass the saved account/profile explicitly to launch, quota, logs, status, output and stop. Do not switch the global active account to implement concurrency. Explicit `use` changes the default for later unnamed calls only. Inspect current shared resource claims before any removal or change that affects a running job; unknown runs remain occupied.

Ask for missing provider or identity only when the existing task/receipt does not determine it. Keep authentication in the provider's supported sign-in flow and local credential store. A status answer or account list is plain text; an account mutation requires the user's actual requested change, not a decorative picker.

Before an account decision, read `presence-mode` / `kaggle_presence action=get` and reuse the user's existing authorization. Presence controls optional clarification; it does not revoke an explicit requested action. Kaggle metadata remains in `~/.kaggle-agent/accounts.json`; `KAGGLE_AGENT_HOME` redirects the isolated store. Colab retains its separate ADC/profile store. Never copy either store into shared task state.
