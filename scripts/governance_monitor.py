#!/usr/bin/env python3
"""Read-only Koios collector. Publish only validated, public mainnet records."""
import argparse
import datetime as dt
import html
import json
import re
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
BASE = "https://api.koios.rest/api/v1/"
PAGE = 100
EPOCH_SECONDS = 432000
CLOSED = ("ratified_epoch", "enacted_epoch", "dropped_epoch", "expired_epoch")
PROPOSAL_FIELDS = ("proposal_id", "proposal_tx_hash", "proposal_index", "proposal_type",
                   "proposed_epoch", "expiration", "block_time", *CLOSED)
VOTE_FIELDS = ("proposal_id", "proposal_tx_hash", "proposal_index", "voter_id",
               "voter_role", "vote", "vote_tx_hash", "block_time", "block_height", "epoch_no")
HEX = re.compile(r"^[0-9a-f]{64}$")
ACTION = re.compile(r"^gov_action1[023456789acdefghjklmnpqrstuvwxyz]+$")
SPO_YES = {"NoConfidence", "NewCommittee", "UpdateCommittee", "HardForkInitiation", "InfoAction"}
SPO_NO = {"TreasuryWithdrawals", "NewConstitution"}
# CIP-1694 names and common CLI/Koios aliases. Other parameters remain review-needed.
SECURITY = {"maxblockbodysize", "maxtxsize", "maxblockheadersize", "maxvaluesize",
            "maxblockexecutionunits", "txfeeperbyte", "txfeefixed", "utxocostperbyte",
            "govactiondeposit", "minfeerefscriptcostperbyte", "maxbbsize", "maxbhsize",
            "maxvalsize", "minfeea", "minfeeb", "coinsperutxobyte", "minfeearefscriptcostperbyte",
            "maxblocksize", "maxheadersize", "maxblockexmem", "maxblockexsteps",
            "minfeeconstant", "minfeecoefficient"}
KNOWN_NONSECURITY = {"minpoolcost", "poolpledgeinfluence", "a0", "nopt", "rho", "tau",
                     "monetaryexpansion", "treasurycut", "poolretiremaxepoch",
                     "stakeaddressdeposit", "stakepooldeposit", "drepdeposit",
                     "drepactivity", "govactionlifetime"}

def require(ok, message):
    if not ok:
        raise ValueError(message)

def iso(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat(timespec="seconds")

def integer(value, name):
    require(type(value) is int and value >= 0, "Invalid integer: " + name)
    return value

def norm_key(value):
    return re.sub("[^a-z0-9]", "", value.lower())

def query(endpoint, params=None, body=None, exact=False):
    url = BASE + endpoint + ("?" + urlencode(params) if params else "")
    headers = {"Accept": "application/json", "User-Agent": "RCADA-governance-monitor/0.1"}
    if exact:
        headers["Prefer"] = "count=exact"
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    for attempt in range(3):
        try:
            time.sleep(0.4)
            with urlopen(Request(url, data=data, headers=headers), timeout=30) as response:
                raw = response.read(25_000_001)
                cr = response.headers.get("Content-Range", "")
            require(len(raw) <= 25_000_000, endpoint + ": response too large")
            rows = json.loads(raw)
            require(isinstance(rows, list) and all(isinstance(r, dict) for r in rows),
                    endpoint + ": expected array of objects")
            return rows, cr
        except (HTTPError, URLError, TimeoutError) as exc:
            if isinstance(exc, HTTPError) and exc.code not in (408, 429, 500, 502, 503, 504):
                # PostgREST can return 416 for a final empty page when total is unknown.
                # Never treat an error as successful completion.
                raise
            if attempt == 2:
                raise
            time.sleep(3 * (attempt + 1))
    raise RuntimeError("Unexpected retry state")

def paginate(endpoint, filters, order, key, fields, fetch=query):
    rows, seen, offset, expected = [], set(), 0, None
    for _ in range(1000):
        page, content_range = fetch(endpoint, dict(filters, order=order, limit=PAGE, offset=offset), exact=True)
        if content_range:
            match = re.fullmatch(r"(?:(\d+)-(\d+)|\*)/(\d+|\*)", content_range)
            require(match is not None, endpoint + ": unexpected Content-Range")
            start, end, count = match.groups()
            if page and start is not None:
                require(int(start) == offset and int(end) == offset + len(page) - 1,
                        endpoint + ": page range mismatch")
            if count != "*":
                count = int(count)
                require(expected is None or expected == count, endpoint + ": total changed during collection")
                expected = count
        require(len(page) <= PAGE, endpoint + ": page size exceeded")
        for row in page:
            require(set(fields) <= row.keys(), endpoint + ": required fields missing")
            identity = key(row)
            require(identity not in seen, endpoint + ": duplicate/pagination overlap")
            seen.add(identity)
            rows.append(row)
        offset += len(page)
        if expected is not None:
            require(offset <= expected, endpoint + ": count exceeded")
            if offset == expected:
                break
            require(bool(page), endpoint + ": incomplete pages")
        elif not page:
            break
    else:
        raise ValueError(endpoint + ": pagination safety limit exceeded")
    print(endpoint + ": " + str(len(rows)) + " rows, count=" + str(expected))
    return rows, {"rows": len(rows), "reported_total": expected,
                  "completion": "exact_count" if expected is not None else "empty_terminal_page"}

def action_key(row):
    tx = row["proposal_tx_hash"]
    require(isinstance(tx, str) and HEX.fullmatch(tx), "Invalid proposal hash")
    return (tx, integer(row["proposal_index"], "proposal_index"))

def validate_action_id(row):
    value = row["proposal_id"]
    require(isinstance(value, str) and ACTION.fullmatch(value), "Invalid governance action ID")
    return value

def tip(max_age):
    rows, _ = query("tip")
    require(len(rows) == 1, "Expected one chain tip")
    row = rows[0]
    for key in ("epoch_no", "block_time", "epoch_slot", "block_height"):
        integer(row[key], key)
    require(0 <= row["epoch_slot"] < EPOCH_SECONDS, "Unexpected epoch length/slot")
    require(isinstance(row["hash"], str) and HEX.fullmatch(row["hash"]), "Invalid tip hash")
    age = time.time() - row["block_time"]
    require(-60 <= age <= max_age, "Chain tip stale or in future")
    return row

def lifecycle(row, epoch):
    expiry = integer(row["expiration"], "expiration")
    proposed = integer(row["proposed_epoch"], "proposed_epoch")
    require(proposed <= epoch and expiry >= proposed, "Invalid proposal epoch range")
    for field in CLOSED:
        if row[field] is not None:
            integer(row[field], field)
    for field in ("enacted_epoch", "expired_epoch", "dropped_epoch", "ratified_epoch"):
        if row[field] is not None:
            # A future lifecycle marker is not proof of closure yet.
            return field.removesuffix("_epoch") if row[field] <= epoch else "review"
    # Koios expiration is the reported closing boundary epoch; if it has
    # arrived but no terminal marker is present, flag instead of hiding it.
    return "active" if expiry > epoch else "review"

def spo_eligibility(row):
    kind = row["proposal_type"]
    if kind in SPO_YES:
        return "eligible"
    if kind in SPO_NO:
        return "not_applicable"
    if kind == "ParameterChange":
        params = row.get("param_proposal")
        if isinstance(params, dict) and params:
            keys = {norm_key(k) for k, v in params.items() if v is not None}
            if keys & SECURITY:
                return "eligible"
            if keys and keys <= KNOWN_NONSECURITY:
                return "not_applicable"
    return "review"

def latest_vote(rows):
    if not rows:
        return {"status": "unvoted", "vote": None}
    height = max(row["block_height"] for row in rows)
    candidates = [r for r in rows if r["block_height"] == height]
    if len(candidates) != 1:
        # No intra-block tx order in this endpoint: do not guess.
        return {"status": "review", "vote": None, "candidate_tx_hashes":
                sorted(r["vote_tx_hash"] for r in candidates)}
    row = candidates[0]
    return {"status": "voted", "vote": row["vote"], "vote_tx_hash": row["vote_tx_hash"],
            "voted_at_utc": iso(row["block_time"]), "block_height": height,
            "amended_or_repeated": len(rows) > 1}

def metadata_title(value):
    if isinstance(value, str):
        return " ".join(value.split())[:250] or None
    if isinstance(value, dict):
        for key in ("@value", "value"):
            if isinstance(value.get(key), str):
                return metadata_title(value[key])
    if isinstance(value, list):
        for item in value:
            found = metadata_title(item)
            if found:
                return found
    return None

def title_of(row):
    metadata = row.get("meta_json")
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except (ValueError, TypeError):
            return None
    if isinstance(metadata, dict):
        for container in (metadata.get("body"), metadata):
            if isinstance(container, dict):
                for key in ("title", "CIP108:title", "cip108:title"):
                    found = metadata_title(container.get(key))
                    if found:
                        return found
    return None

def display_title(row, labels):
    name = title_of(row)
    if name:
        return name, "koios_anchor_metadata"
    name = metadata_title(labels.get(row["proposal_id"]))
    if name:
        return name, "configured_display_label_unverified"
    return None, "unavailable"

def withdrawal_total(row):
    if row["proposal_type"] != "TreasuryWithdrawals":
        return None
    items = row.get("withdrawal")
    if not isinstance(items, list) or not items:
        return None
    try:
        amounts = [item.get("amount", item.get("amount_lovelace")) for item in items]
        if any(isinstance(x, bool) or not re.fullmatch(r"\d+", str(x)) for x in amounts):
            return None
        return sum(int(x) for x in amounts)
    except (AttributeError, TypeError):
        return None

def public_vote(row):
    return {k: row[k] for k in VOTE_FIELDS} | {
        "voted_at_utc": iso(row["block_time"]), "meta_hash": row.get("meta_hash")}

def collect(config):
    require(config["network"] == "mainnet", "Only mainnet is supported")
    drep, pool = config["drep_id"], config["pool_id"]
    require(drep.startswith("drep1") and pool.startswith("pool1"), "Invalid voter configuration")
    start = tip(config["max_tip_age_seconds"])
    epoch, cutoff = start["epoch_no"], start["block_time"]
    epoch_start = cutoff - start["epoch_slot"]
    filters = {"block_time": "lte." + str(cutoff)}
    proposals, pstats = paginate("proposal_list", filters, "proposal_tx_hash.asc,proposal_index.asc",
                                 action_key, PROPOSAL_FIELDS)
    require(bool(proposals), "No proposals returned on mainnet")
    by_key = {}
    by_id = {}
    for row in proposals:
        key, action_id = action_key(row), validate_action_id(row)
        require(action_id not in by_id, "Duplicate governance action ID")
        require(integer(row["block_time"], "proposal block_time") <= cutoff, "Proposal after cutoff")
        lifecycle(row, epoch)
        by_key[key], by_id[action_id] = row, row
    identity, _ = query("drep_info", body={"_drep_ids": [drep]})
    require(len(identity) == 1 and identity[0]["drep_id"] == drep, "DRep identity mismatch")
    info = identity[0]
    require(type(info["active"]) is bool and "drep_status" in info, "Missing DRep status")
    histories, stats, grouped = {}, {}, {}
    for role, voter in (("DRep", drep), ("SPO", pool)):
        def vote_key(row):
            return (row["vote_tx_hash"], *action_key(row), row["voter_id"])
        rows, stats[role] = paginate("vote_list", dict(filters, voter_id="eq." + voter),
            "vote_tx_hash.asc,proposal_tx_hash.asc,proposal_index.asc", vote_key, VOTE_FIELDS)
        for row in rows:
            require(row["voter_id"] == voter and row["voter_role"] == role, "Unexpected voter or role")
            require(row["vote"] in ("Yes", "No", "Abstain"), "Unexpected vote value")
            require(isinstance(row["vote_tx_hash"], str) and HEX.fullmatch(row["vote_tx_hash"]), "Invalid vote hash")
            require(integer(row["block_time"], "vote block_time") <= cutoff, "Vote after cutoff")
            integer(row["block_height"], "vote block_height")
            require(integer(row["epoch_no"], "vote epoch") <= epoch, "Vote from future epoch")
            key = action_key(row)
            require(key in by_key and row["proposal_id"] == by_key[key]["proposal_id"],
                    "Vote references unknown/mismatched proposal")
            grouped.setdefault((role, key), []).append(row)
        histories[role] = sorted((public_vote(r) for r in rows),
                                  key=lambda r: (r["block_height"], r["vote_tx_hash"], r["proposal_id"]), reverse=True)
    control = config.get("historical_control")
    if control:
        require(any(r["vote_tx_hash"] == control["vote_tx_hash"] and r["vote"] == control["vote"]
                    for r in histories["DRep"]), "Historical control missing")
    end = tip(config["max_tip_age_seconds"])
    require(end["epoch_no"] == epoch and end["block_height"] >= start["block_height"]
            and end["block_time"] >= cutoff, "Chain epoch changed or tip regressed; rerun")
    previous = {}
    old = ROOT / "data" / "active_actions.json"
    if old.exists():
        prior = json.loads(old.read_text())
        previous = {r["proposal_id"]: r for r in prior.get("actions", [])}
    labels = config.get("action_title_labels", {})
    require(isinstance(labels, dict), "Invalid display label configuration")
    titles = {}
    for r in proposals:
        name, _ = display_title(r, labels)
        if name:
            titles.setdefault(" ".join(name.casefold().split()), []).append(r["proposal_id"])
    actions, closed = [], []
    for row in proposals:
        key, action_id = action_key(row), row["proposal_id"]
        state = lifecycle(row, epoch)
        if state not in ("active", "review"):
            closed.append({"proposal_id": action_id, "lifecycle": state,
                           **{k: row[k] for k in CLOSED}})
            continue
        name, title_source = display_title(row, labels)
        deadline = epoch_start + (row["expiration"] - epoch) * EPOCH_SECONDS
        spo = spo_eligibility(row)
        known_type = row["proposal_type"] in SPO_YES | SPO_NO | {"ParameterChange"}
        dr = latest_vote(grouped.get(("DRep", key), []))
        sp = latest_vote(grouped.get(("SPO", key), []))
        if spo == "not_applicable":
            sp = {"status": "not_applicable", "vote": None} if sp["status"] == "unvoted" else {"status": "review", "vote": sp["vote"]}
        elif spo == "review":
            sp["status"] = "review"
        if state == "review" or not known_type:
            dr["status"] = "review"
            if sp["status"] != "not_applicable":
                sp["status"] = "review"
        comparable = titles.get(" ".join(name.casefold().split()), []) if name else []
        actions.append({"proposal_id": action_id, "proposal_tx_hash": key[0], "proposal_index": key[1],
            "title": name, "title_source": title_source, "proposal_type": row["proposal_type"], "lifecycle": state,
            "proposed_epoch": row["proposed_epoch"], "expiration_epoch": row["expiration"],
            "estimated_expiry_boundary_utc": iso(deadline),
            "next_epoch_boundary_utc": iso(epoch_start + EPOCH_SECONDS),
            "days_to_estimated_expiry": round((deadline - cutoff) / 86400, 2),
            "early_ratification_possible": row["proposal_type"] != "InfoAction",
            "treasury_withdrawal_lovelace": withdrawal_total(row),
            "anchor_hash": row.get("meta_hash"), "anchor_metadata_valid": row.get("meta_is_valid"),
            "previous_gov_action_proposal_id": row.get("previous_gov_action_proposal_id"),
            "possible_same_title_action_ids": sorted(x for x in comparable if x != action_id),
            "new_since_previous_snapshot": action_id not in previous if old.exists() else None,
            "drep": dr, "spo_eligibility": spo, "spo": sp,
            "action_url": "https://cardanoscan.io/govAction/" + action_id})
    actions.sort(key=lambda r: (r["expiration_epoch"], r["proposal_id"]))
    counts = {"active": sum(r["lifecycle"] == "active" for r in actions),
              "lifecycle_review": sum(r["lifecycle"] == "review" for r in actions),
              "drep_outstanding": sum(r["drep"]["status"] == "unvoted" for r in actions),
              "spo_outstanding": sum(r["spo"]["status"] == "unvoted" for r in actions),
              "drep_review": sum(r["drep"]["status"] == "review" for r in actions),
              "spo_review": sum(r["spo"]["status"] == "review" for r in actions)}
    generated = iso(time.time())
    status = {"schema_version": 1, "network": "mainnet", "label": config["label"],
              "data_source": BASE, "generated_at_utc": generated, "last_successful_run": generated,
              "chain_tip_time": iso(cutoff), "epoch": epoch, "block_hash": start["hash"],
              "block_height": start["block_height"], "observed_end_tip_hash": end["hash"],
              "complete": True, "validation_scope": "Koios pagination, identity, cross-reference and tip checks; not independent ledger proof",
              "freshness_hours": config["freshness_hours"], "pagination": {"proposals": pstats, **stats},
              "drep": {"id": drep, "active": info["active"], "status": info["drep_status"],
                       "expires_epoch_no": info.get("expires_epoch_no")},
              "spo": {"id": pool}, "counts": counts,
              "all_clear_at_snapshot": info["active"] and not any(counts[k] for k in
                  ("drep_outstanding", "spo_outstanding", "drep_review", "spo_review", "lifecycle_review")),
              "deadline_basis": "Estimated start of Koios expiration epoch, derived from mainnet tip slot; verify explorer/ledger deadline. Earlier ratification possible.",
              "first_snapshot": not old.exists()}
    return status, actions, histories, closed

def markdown_text(value):
    # Treat anchor-derived text as display data, never as HTML or Markdown instructions.
    value = html.escape(" ".join(str(value).split()), quote=False)
    return re.sub(r"([\\\x60*_\[\]{}|])", r"\\\1", value)

def publish(status, actions, histories, closed):
    data = ROOT / "data"
    data.mkdir(exist_ok=True)
    common = {k: status[k] for k in ("schema_version", "network", "generated_at_utc", "block_hash")}
    outputs = {"status.json": status, "active_actions.json": common | {"actions": actions},
               "drep_votes.json": common | {"votes": histories["DRep"]},
               "spo_votes.json": common | {"votes": histories["SPO"]},
               "closed_actions.json": common | {"actions": closed}}
    for name, obj in outputs.items():
        temp = data / (name + ".tmp")
        temp.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        temp.replace(data / name)
    lines = ["# Governance status", "", "Public chain-derived snapshot; not a voting recommendation.",
             "", "Generated UTC: " + status["generated_at_utc"], "",
             "Chain tip UTC: " + status["chain_tip_time"] + " | Epoch: " + str(status["epoch"]), "",
             "DRep active: " + str(status["drep"]["active"]) + " | Reported expiry epoch: " +
             str(status["drep"]["expires_epoch_no"]), "",
             "Snapshot becomes ageing after " + str(status["freshness_hours"]) + " hours. "
             "Check the latest workflow run for failures; a prior successful snapshot is retained.", "",
             "## Counts", ""]
    lines += ["- " + k.replace("_", " ") + ": " + str(v) for k, v in status["counts"].items()]
    lines += ["", "## Open actions and unresolved lifecycle records", "",
              "| Action | Type | Expiry epoch | Estimated boundary UTC | DRep | SPO |",
              "|---|---|---:|---|---|---|"]
    for row in actions:
        label = markdown_text(row["title"] or row["proposal_id"])
        if row["title_source"] == "configured_display_label_unverified":
            label += " (display label)"
        vote = lambda r: r["status"] + (" (" + r["vote"] + ")" if r["vote"] else "")
        lines.append("| [" + label + "](" + row["action_url"] + ") | " +
                     markdown_text(row["proposal_type"]) + " | " + str(row["expiration_epoch"]) +
                     " | " + row["estimated_expiry_boundary_utc"] + " | " + vote(row["drep"]) +
                     " | " + vote(row["spo"]) + " |")
    lines += ["", status["deadline_basis"], "",
              "Full exact IDs and transaction evidence are in the JSON files under data/.",
              "An all-clear is valid only as of this snapshot, subject to its source and freshness limits.", ""]
    temp = ROOT / "GOVERNANCE_STATUS.md.tmp"
    temp.write_text("\n".join(lines), encoding="utf-8")
    temp.replace(ROOT / "GOVERNANCE_STATUS.md")

def self_test():
    sample = {k: None for k in CLOSED} | {"expiration": 675, "proposed_epoch": 668,
                                             "proposal_type": "TreasuryWithdrawals"}
    assert lifecycle(sample, 672) == "active"
    assert lifecycle(sample, 675) == "review"
    assert lifecycle(sample | {"ratified_epoch": 673}, 674) == "ratified"
    assert spo_eligibility(sample) == "not_applicable"
    assert spo_eligibility({"proposal_type": "InfoAction"}) == "eligible"
    assert spo_eligibility({"proposal_type": "ParameterChange", "param_proposal": {"max_tx_size": 1}}) == "eligible"
    assert spo_eligibility({"proposal_type": "ParameterChange", "param_proposal": {"unknown": 1}}) == "review"
    assert spo_eligibility({"proposal_type": "ParameterChange", "param_proposal": {"min_pool_cost": 1}}) == "not_applicable"
    v = {"block_height": 1, "vote": "Yes", "vote_tx_hash": "a", "block_time": 1}
    w = v | {"block_height": 2, "vote": "Abstain", "vote_tx_hash": "b"}
    assert latest_vote([])["status"] == "unvoted"
    assert latest_vote([v, w])["vote"] == "Abstain"
    assert latest_vote([v, w | {"block_height": 1}])["status"] == "review"
    def fake(endpoint, params, exact):
        offset = params["offset"]
        return ([{"id": offset}], str(offset) + "-" + str(offset) + "/2")
    rows, stat = paginate("fixture", {}, "id.asc", lambda r: r["id"], ("id",), fetch=fake)
    assert len(rows) == 2 and stat["reported_total"] == 2
    def broken(endpoint, params, exact):
        return ([{"id": 0}], str(params["offset"]) + "-" + str(params["offset"]) + "/2")
    try:
        paginate("fixture", {}, "id.asc", lambda r: r["id"], ("id",), fetch=broken)
    except ValueError:
        pass
    else:
        raise AssertionError("Duplicate pages accepted")
    assert title_of({"meta_json": {"body": {"title": {"@value": "Example"}}}}) == "Example"
    assert title_of({"meta_json": '{"body":{"title":"Example"}}'}) == "Example"
    assert display_title({"proposal_id": "a"}, {"a": "Example"}) == ("Example", "configured_display_label_unverified")
    assert display_title({"proposal_id": "b"}, {"a": "Example"}) == (None, "unavailable")
    print("Self-tests passed")

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        self_test()
        return
    config = json.loads((ROOT / "config" / "voters.json").read_text())
    status, actions, histories, closed = collect(config)
    publish(status, actions, histories, closed)
    print(json.dumps(status["counts"], indent=2))
    print("Validated snapshot generated at " + status["generated_at_utc"])

if __name__ == "__main__":
    main()
