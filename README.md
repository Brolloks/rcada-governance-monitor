# RCADA Governance Monitor

Open-source Cardano governance monitoring and automated voting reconciliation for DReps and SPOs.

## Purpose

A lightweight, read-only Cardano mainnet collector using the public Koios API and GitHub Actions. It reconciles public voter records with governance action IDs, without wallet credentials or access to pool infrastructure. It does not vote, sign, assess proposals or publish voting rationales.

- [Current governance report](GOVERNANCE_STATUS.md)
- [Snapshot status](data/status.json)
- [Active actions](data/active_actions.json)
- [DRep votes](data/drep_votes.json)
- [SPO votes](data/spo_votes.json)
- [Closed actions](data/closed_actions.json)

RCADA's separately maintained [public rationale archive](https://github.com/Brolloks/rcada-drep-votes) remains the record of published rationales. The blockchain is authoritative for votes.

## Run your own instance

1. Fork or copy this repository. Remove inherited generated data before your first run so it cannot be confused with your own snapshot.
2. Edit `config/voters.json`: set your label, public CIP-129 DRep ID and public pool ID. Replace the historical control with a known vote for your DRep, or omit it if unavailable. Remove RCADA-specific action display labels if not needed. Mainnet only.
3. Enable GitHub Actions for your repository. Allow the monitor job's repository-scoped `contents: write` permission to publish snapshots. Review branch protection and workflow settings; do not grant personal access tokens or wallet secrets.
4. In Actions, select **Koios connectivity test** for RCADA's original diagnostic (it is hard-coded to RCADA), or **RCADA Governance Monitor** for your configured collector. Run the latter manually on main and verify each step and output before relying on the schedule.
5. The monitor is configured for 06:17 UTC daily; change the cron expression in `.github/workflows/governance-monitor.yml` if desired. GitHub scheduling is best-effort; check workflow health.

Python 3.9+ standard library only. From the repository root, run:

```sh
python3 scripts/governance_monitor.py --self-test
python3 scripts/governance_monitor.py
```

The second command retrieves live public data and writes local snapshot files. It does not push commits itself. The workflow publishes the six outputs in one commit after successful collection. Standard public GitHub-hosted runner usage and the Koios public tier are expected to incur no additional subscription cost; provider limits and policies can change.

## Method and validation

The collector reads Koios `tip`, `proposal_list`, `drep_info` and `vote_list`. It checks tip age, paginates deterministically, compares exact counts when available, validates public voter identity and role, checks proposal transaction hash/index references, and tests a known historical vote if configured. With an unspecified API count, a terminal empty page is used rather than claiming an independently verified total.

Latest votes are determined by block height; competing votes within the same block are flagged for review, not guessed. Yes, No and Abstain are cast votes. DRep and SPO eligibility and histories are kept separate. Unknown parameter-change eligibility and ambiguous lifecycle states require review. Same-title proposals are only possible matches; exact action IDs are always used for reconciliation.

Title extraction attempts Koios anchor metadata (including structured title values). If unavailable, exact-ID configured labels are marked as unverified display labels; otherwise the action ID is displayed. Such labels are not evidence of anchor validity. No arbitrary anchor URLs are fetched.

## Freshness and limitations

- Verify that generated timestamps and block hashes agree across all snapshot files and that the latest workflow run succeeded.
- Up to 26 hours: fresh only if the required validations pass. 26–36 hours: ageing; investigate. Over 36 hours: stale. An incomplete or failed run cannot support an all-clear.
- On failure the workflow does not publish partial results; the preceding successful snapshot remains. Inspect Actions for failure details.
- Koios is an indexed third-party source. Exact counts demonstrate internal consistency, not independent ledger proof. Check critical actions and deadlines with another explorer or the ledger before voting.
- Expiry timestamps are estimated from epoch boundaries, not guaranteed last voting times. Earlier ratification may be possible. Do not postpone review until the estimated expiry.
- An all-clear is a statement about the validated snapshot only, not a guarantee that no proposal or vote changed afterwards.
- Public outputs are data, not an endorsement, decision or governance recommendation. Do not include private deliberations, credentials or infrastructure details.

## Validation record

On 9 December 2026, the manual Koios diagnostic passed six checks. The first production run retrieved 166 proposal records, 121 DRep vote records and 19 SPO vote records, with exact counts, and published six files. These are dated test results, not live figures.

- [Diagnostic run](https://github.com/Brolloks/rcada-governance-monitor/actions/runs/48405470902)
- [Production run](https://github.com/Brolloks/rcada-governance-monitor/actions/runs/48406970712)

The initial snapshot's missing titles prompted an update to metadata extraction and labelled fallback display names. The updated workflow still requires a live rerun. Independent explorer reconciliation is also outstanding.

## Licence

MIT; see [LICENSE](LICENSE).
