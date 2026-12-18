"""Bind derived returns to the candidate actually used during evaluation."""
from collections.abc import Mapping
from datetime import date

from ai_stock_sentinel.calibration.forward_validation import candidate_key
from ai_stock_sentinel.calibration.twse_rights_recovery import RESEARCH_VERSION as RESEARCH_VALIDATION_VERSION
from ai_stock_sentinel.daily_radar.source_snapshots import fingerprint

PROOF_KEY = 'validation_input'
VERSION = 'radar-validation-input-v1'
UNVERIFIED = 'validation_input_unverified'
ORIGIN_SHIFTED = 'observation_origin_shifted'


def validation_candidate_revision(candidate):
    values = {k: v for k, v in candidate.items() if k != 'name'}
    # Evaluation may receive the full snapshot or its SQL projection. Exclude
    # unrelated replay/history blobs exactly as the projection does.
    def mapping(value):
        return value if isinstance(value, Mapping) else {}
    if 'input_snapshot' in values:
        snapshot = mapping(values['input_snapshot'])
        replay_context = mapping(mapping(snapshot.get('replay_input')).get('market_context'))
        values['input_snapshot'] = {
            'ohlcv': {'close': mapping(snapshot.get('ohlcv')).get('close')},
            'indicators': {k: mapping(snapshot.get('indicators')).get(k)
                for k in ('support_level', 'resistance_level', 'ma20', 'ma60')},
            'versions': snapshot.get('versions') or {}, 'selection_version': snapshot.get('selection_version'),
            'market_context': {'regime': mapping(snapshot.get('market_context')).get('regime')},
            'replay_input': {'market_context': {'benchmark': {
                'symbol': mapping(replay_context.get('benchmark')).get('symbol')}}},
        }
    if 'score_breakdown' in values:
        scores = mapping(values['score_breakdown'])
        market_details = mapping(mapping(scores.get('market_context')).get('details'))
        values['score_breakdown'] = {
            'relative_strength': {k: mapping(scores.get('relative_strength')).get(k)
                for k in ('freshness', 'relative_value')},
            'market_context': {'details': {'regime': market_details.get('regime')}},
        }
    if candidate.get('selection_status') == 'shadow':
        values.pop('observation_origin', None)
    return fingerprint(values)


def validation_candidate_core_revision(candidate):
    """Use exactly the v1 projection, excluding only the cross-run origin."""
    return validation_candidate_revision({k: v for k, v in candidate.items() if k != 'observation_origin'})


def _input_proof(candidate, version):
    from ai_stock_sentinel.daily_radar.forward_validation import FORWARD_VALIDATION_VERSION

    proof = {'version': VERSION, 'candidate_revision': validation_candidate_revision(candidate)}
    if version in (RESEARCH_VALIDATION_VERSION, FORWARD_VALIDATION_VERSION):
        proof['core_revision'] = validation_candidate_core_revision(candidate)
    origin = candidate.get('observation_origin')
    if version == FORWARD_VALIDATION_VERSION and isinstance(origin, Mapping):
        proof['observation_origin'] = dict(origin)
    return proof


def bind_validation_input(candidate, row):
    proof = _input_proof(candidate, row.get('validation_version'))
    return dict(row) | {'outcome': dict(row.get('outcome') or {}) | {PROOF_KEY: proof}}


def bind_validation_inputs(candidates, rows):
    by_key = {candidate_key(c): c for c in candidates}
    return [bind_validation_input(by_key[candidate_key(dict(row) | {'record_date': row.get('signal_date')})], row)
            for row in rows]


def has_prior_observation(candidate):
    """Match evaluate_observation's date and candidate identity for a repeat."""
    origin = candidate.get('observation_origin')
    if (not isinstance(origin, Mapping) or origin.get('scope') != 'available_public_history'
            or origin.get('candidate_id') is None or candidate.get('candidate_id') is None):
        return False
    try:
        first = date.fromisoformat(origin.get('first_seen_date'))
        signal = date.fromisoformat(candidate.get('record_date'))
    except (TypeError, ValueError):
        return False
    return first < signal or (first == signal and origin['candidate_id'] != candidate['candidate_id'])


def observation_origin_only_drift(candidate, row):
    """Verify the previous binding before allowing an earlier public observation."""
    from ai_stock_sentinel.daily_radar.forward_validation import FORWARD_VALIDATION_VERSION

    if (candidate.get('selection_status') != 'selected' or row.get('status') != 'validated'
            or not has_prior_observation(candidate)):
        return False
    payload = row.get('outcome')
    proof = payload.get(PROOF_KEY) if isinstance(payload, Mapping) else None
    if not isinstance(proof, Mapping) or proof.get('version') != VERSION:
        return False
    if row.get('validation_version') == FORWARD_VALIDATION_VERSION:
        diagnostic = payload.get('observation_diagnostic')
        if not isinstance(diagnostic, Mapping) or diagnostic.get('origin_scope') != 'available_public_history':
            return False
        if 'core_revision' in proof:
            prior_origin = proof.get('observation_origin')
            if (proof['core_revision'] != validation_candidate_core_revision(candidate)
                    or not isinstance(prior_origin, Mapping) or prior_origin.get('candidate_id') is None
                    or prior_origin.get('scope') != 'available_public_history'
                    or diagnostic.get('first_seen_date') != prior_origin.get('first_seen_date')):
                return False
            prior = dict(candidate) | {'observation_origin': prior_origin}
            if validation_candidate_revision(prior) != proof.get('candidate_revision'):
                return False
            new_origin = candidate['observation_origin']
            try:
                old_first = date.fromisoformat(prior_origin.get('first_seen_date'))
                new_first = date.fromisoformat(new_origin['first_seen_date'])
            except (TypeError, ValueError):
                return False
            return new_first < old_first or (
                new_first == old_first and prior_origin['candidate_id'] == candidate['candidate_id']
                and new_origin['candidate_id'] != candidate['candidate_id'])
        if diagnostic.get('first_seen_date') != candidate['record_date']:
            return False
    elif row.get('validation_version') != RESEARCH_VALIDATION_VERSION:
        return False
    # Legacy v1 proofs did not save the origin. Only the signal itself can be reconstructed.
    prior_origin = {'first_seen_date': candidate['record_date'], 'candidate_id': candidate['candidate_id'],
                    'scope': 'available_public_history'}
    prior = dict(candidate) | {'observation_origin': prior_origin}
    return validation_candidate_revision(prior) == proof.get('candidate_revision')


def validation_inputs_match(candidate, row, *, revisions=None):
    payload = row.get('outcome') or {}
    if not isinstance(payload, Mapping):
        return False
    proof = payload.get(PROOF_KEY)
    if proof is None:
        # Legacy terminal skips have no return to certify. Their current signal
        # date/event/window evidence is checked by terminal_integrity separately.
        return row.get('status') != 'validated' and row.get('skip_reason') != UNVERIFIED
    if not isinstance(proof, Mapping) or proof.get('version') != VERSION:
        return False
    if revisions is None:
        expected = validation_candidate_revision(candidate)
    else:
        key = candidate_key(candidate)
        if key not in revisions:
            revisions[key] = validation_candidate_revision(candidate)
        expected = revisions[key]
    if proof.get('candidate_revision') == expected:
        return True
    if row.get('validation_version') != RESEARCH_VALIDATION_VERSION:
        return False
    if 'core_revision' in proof:
        return proof['core_revision'] == validation_candidate_core_revision(candidate)
    return observation_origin_only_drift(candidate, row)


def checked_validation_inputs(candidates, rows, *, revisions=None, preserve_origin_drift=False):
    from ai_stock_sentinel.daily_radar.forward_validation import FORWARD_VALIDATION_VERSION
    from ai_stock_sentinel.daily_radar.trading_status import HISTORICAL_CMODE_UNAVAILABLE

    revisions = {} if revisions is None else revisions
    by_key = {candidate_key(c): c for c in candidates}
    checked = []
    for row in rows:
        key = candidate_key(dict(row) | {'record_date': row.get('signal_date')})
        candidate = by_key.get(key)
        if candidate is None or not (validation_inputs_match(candidate, row, revisions=revisions)
                or (preserve_origin_drift and observation_origin_only_drift(candidate, row))):
            row = dict(row) | {'status': 'skipped', 'skip_reason': UNVERIFIED}
        elif (row.get('status') == 'skipped' and row.get('validation_version') == FORWARD_VALIDATION_VERSION
                and row.get('skip_reason') == HISTORICAL_CMODE_UNAVAILABLE):
            # Reviewed cmode gaps fingerprint the v1 read projection. Keep the full binding
            # in storage and only omit fields we can reproduce exactly from the candidate.
            payload = row.get('outcome') or {}
            proof = payload.get(PROOF_KEY)
            if proof == _input_proof(candidate, FORWARD_VALIDATION_VERSION):
                original = {k: proof[k] for k in ('version', 'candidate_revision')}
                row = dict(row) | {'outcome': dict(payload) | {PROOF_KEY: original}}
        checked.append(row)
    return checked
