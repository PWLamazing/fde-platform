"""Host-only fixed sample release gate. No HTTP endpoint or credentials here."""
import hashlib
import json
from datetime import datetime, timezone


class ReleaseDenied(ValueError):
    pass


def check_release(request_bytes, proof, *, expected_pipeline_sha256, now=None,
                  expected_mr_iid=1, expected_approval_job='fde-sample-test-release-approval',
                  delivery_policy=None,expected_approval_build_number=None,expected_request_id=None):
    if delivery_policy is not None:
        from .generic_delivery import check_generic_release
        return check_generic_release(request_bytes,proof,policy=delivery_policy,
            expected_pipeline_sha256=expected_pipeline_sha256,now=now,expected_mr_iid=expected_mr_iid,
            expected_approval_build_number=expected_approval_build_number,expected_request_id=expected_request_id)
    def require(ok, why):
        if not ok:raise ReleaseDenied(why)
    try:
        r=json.loads(request_bytes)
        require(type(expected_mr_iid) is int and expected_mr_iid>0
                and r['schema']==1 and r['project_id']==2
                and type(r['mr_iid']) is int and r['mr_iid']==expected_mr_iid, 'scope')
        require(r['environment']=='host-disposable-sample' and r['eligible_approver']=='pwl', 'environment/approver')
        require(r['approval_job']==expected_approval_job and r['approval_build_number']==1, 'fixed job')
        require(proof.get('mr_iid',1)==expected_mr_iid, 'MR proof scope')
        if expected_mr_iid!=1:
            require(proof['code_review_verified'] is True
                    and isinstance(r['code_review_receipt_sha256'],str)
                    and len(r['code_review_receipt_sha256'])==64
                    and proof['code_review_receipt_sha256']==r['code_review_receipt_sha256'], 'code review receipt')
        require(r['automatic_proceed'] is False, 'automatic approval forbidden')
        current=now or datetime.now(timezone.utc)
        def age(value):return (current-datetime.fromisoformat(value.replace('Z','+00:00'))).total_seconds()
        require(0<=age(r['created_at'])<=86400, 'expired request')
        require(0<=age(proof['observed_at'])<=300, 'stale platform proof')
        require(proof['pipeline_sha256']==expected_pipeline_sha256, 'trusted pipeline changed')
        require(proof['source_pipeline_sha256']==r['source_pipeline_sha256'], 'source pipeline changed')
        require(proof['artifact_manifest_sha256']==r['artifact_manifest_sha256'], 'artifact manifest changed')
        require(proof['source_build_result']=='SUCCESS', 'source build failed')
        require(proof['main_sha']==r['merged_sha'] and proof['mr_state']=='merged', 'main or MR drift')
        require(proof['image_id']==r['image_id'] and proof['previous_image_id']==r['previous_image_id'], 'image drift')
        require(proof['active_revision']==r['previous_revision'], 'active revision drift')
        require(proof['compose_sha256']==r['compose_before_sha256'], 'active config drift')
        require(proof['result']=='SUCCESS' and proof['building'] is False, 'approval incomplete')
        require(proof['job']==r['approval_job'] and type(proof['build_number']) is int
                and proof['build_number']==r['approval_build_number'], 'approval build drift')
        receipt=proof['receipt']
        require(receipt['schema']==1 and receipt['decision']=='approved'
                and receipt['approver']==r['eligible_approver'], 'actual approver')
        require(receipt['request_sha256']==hashlib.sha256(request_bytes).hexdigest(), 'request digest')
        for key in ('request_id','merged_sha','image_id','bundle_sha256','environment'):
            require(receipt[key]==r[key], 'approval '+key)
        require(receipt['job']==r['approval_job'] and receipt['build_number']==r['approval_build_number'], 'receipt build')
        actions=proof['input_submissions']
        require(len(actions)==1 and actions[0]['approver']==r['eligible_approver']
                and actions[0]['parameters']['CONFIRM_RELEASE'] is True, 'input actor/confirmation')
        return r
    except ReleaseDenied:raise
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ReleaseDenied('incomplete or invalid release proof') from exc
