"""Generic exact-SHA review and release evidence gate; never deploys anything."""
from datetime import datetime,timezone
import hashlib
import json
import re
from uuid import UUID

from .delivery_policy import DeliveryPolicy
from .release_gate import ReleaseDenied


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ReleaseDenied('duplicate request key')
        result[key] = value
    return result


def check_generic_release(request_bytes,proof,*,policy,expected_pipeline_sha256,
                          expected_mr_iid,expected_approval_build_number,expected_request_id,now=None):
    def require(ok,why):
        if not ok: raise ReleaseDenied(why)
    try:
        require(isinstance(policy,DeliveryPolicy) and policy.enabled is True,'delivery project is read-only or unregistered')
        require(isinstance(request_bytes,bytes) and len(request_bytes)<=65536,'bounded request required')
        require(isinstance(expected_pipeline_sha256,str)
                and re.fullmatch('[0-9a-f]{64}',expected_pipeline_sha256),'approval pipeline digest required')
        r=json.loads(request_bytes,object_pairs_hook=_unique_fields)
        require(type(r['schema']) is int and r['schema']==2,'generic delivery schema required')
        require(type(expected_mr_iid) is int and expected_mr_iid>0
                and type(expected_approval_build_number) is int and expected_approval_build_number>0,'explicit MR/build pin required')
        require(str(UUID(expected_request_id))==expected_request_id,'canonical request identity required')
        scope={'project_id':policy.project_id,'repository':policy.repository,'default_branch':policy.default_branch,
               'environment':policy.environment,'eligible_approver':policy.approver,'approval_job':policy.approval_job,
               'validation_job':policy.validation_job,'config_revision':policy.config_revision,'delivery_policy_digest':policy.digest,
               'mr_iid':expected_mr_iid,'approval_build_number':expected_approval_build_number,'request_id':expected_request_id}
        for key,value in scope.items():
            require(r[key]==value and type(r[key]) is type(value),'request scope '+key)
        require(r['automatic_proceed'] is False,'automatic approval forbidden')
        for key in ('merged_sha','source_head_sha','previous_revision'):
            require(isinstance(r[key],str) and re.fullmatch('[0-9a-f]{40}',r[key]),'invalid commit '+key)
        for key in ('bundle_sha256','artifact_manifest_sha256','source_pipeline_sha256','compose_before_sha256','code_review_receipt_sha256'):
            require(isinstance(r[key],str) and re.fullmatch('[0-9a-f]{64}',r[key]),'invalid digest '+key)
        for key in ('image_id','previous_image_id'):
            require(isinstance(r[key],str) and re.fullmatch('sha256:[0-9a-f]{64}',r[key]),'invalid image '+key)
        require(type(r['validation_build_number']) is int and r['validation_build_number']>0,'validation build identity')
        current=now or datetime.now(timezone.utc)
        def age(stamp):
            require(isinstance(stamp,str),'timestamp required')
            value=datetime.fromisoformat(stamp.replace('Z','+00:00'))
            require(value.tzinfo is not None,'timezone required')
            return (current-value).total_seconds()
        require(0<=age(r['created_at'])<=86400,'expired request')
        require(0<=age(proof['observed_at'])<=300,'stale platform proof')
        for key in ('project_id','repository','default_branch','config_revision','delivery_policy_digest','mr_iid'):
            require(proof[key]==scope[key] and type(proof[key]) is type(scope[key]),'platform scope '+key)
        require(proof['target_head_sha']==r['merged_sha'] and proof['mr_state']=='merged'
                and proof['mr_merged_sha']==r['merged_sha']
                and proof['mr_target_branch']==policy.default_branch,'target or MR drift')
        require(proof['reviewed_head_sha']==r['source_head_sha'] and proof['code_review_verified'] is True
                and proof['code_review_receipt_sha256']==r['code_review_receipt_sha256'],'accurate-head code review missing')
        require(proof['tested_sha']==r['merged_sha'] and proof['source_build_result']=='SUCCESS'
                and proof['validation_job']==policy.validation_job
                and type(proof['validation_build_number']) is int
                and proof['validation_build_number']==r['validation_build_number'],'exact-SHA Jenkins evidence missing')
        require(proof['pipeline_sha256']==proof['executed_pipeline_sha256']==expected_pipeline_sha256,
                'trusted approval pipeline changed')
        require(0<=age(proof['approval_observed_at'])<=300,'stale Jenkins approval observation')
        for key in ('source_pipeline_sha256','artifact_manifest_sha256','image_id','previous_image_id'):
            require(proof[key]==r[key],'artifact/pipeline binding '+key)
        require(proof['active_revision']==r['previous_revision'] and proof['compose_sha256']==r['compose_before_sha256'],'active environment drift')
        require(proof['status']=='completed-observed' and proof['result']=='SUCCESS'
                and proof['building'] is False and proof['pending_inputs']==[],'approval incomplete')
        require(proof['job']==policy.approval_job and type(proof['build_number']) is int
                and proof['build_number']==expected_approval_build_number,'approval build drift')
        require(isinstance(proof['receipt_json'],str) and len(proof['receipt_json'])<=8192,
                'one bounded approval receipt required')
        receipt=json.loads(proof['receipt_json'],object_pairs_hook=_unique_fields)
        require(receipt['schema']==2 and type(receipt['schema']) is int
                and receipt['decision']=='approved' and receipt['approver']==policy.approver,'actual approver')
        require(receipt['request_sha256']==hashlib.sha256(request_bytes).hexdigest(),'request bytes changed')
        for key in ('request_id','merged_sha','image_id','bundle_sha256','environment','project_id','repository','default_branch','delivery_policy_digest'):
            require(receipt[key]==r[key] and type(receipt[key]) is type(r[key]),'approval binding '+key)
        require(receipt['job']==policy.approval_job and type(receipt['build_number']) is int
                and receipt['build_number']==expected_approval_build_number,'receipt build')
        actions=proof['input_submissions']
        require(isinstance(actions,list) and len(actions)==1 and actions[0]['step']=='input'
                and actions[0]['input_id']=='Release-approval' and actions[0]['approver']==policy.approver
                and actions[0]['parameters']['APPROVED_BY']==policy.approver
                and actions[0]['parameters']['CONFIRM_RELEASE'] is True,'input actor or confirmation')
        return r
    except ReleaseDenied: raise
    except (KeyError,TypeError,ValueError,OverflowError) as exc:
        raise ReleaseDenied('incomplete or invalid generic delivery evidence') from exc


def render_generic_approval(template, request_bytes, *, policy, mr_iid, build_number, request_id):
    """Render from a trusted template and explicit host pins, never source code."""
    if not isinstance(policy, DeliveryPolicy) or not policy.enabled:
        raise ReleaseDenied('delivery project is read-only or unregistered')
    if type(mr_iid) is not int or mr_iid <= 0 or type(build_number) is not int or build_number <= 0:
        raise ReleaseDenied('explicit MR and build pins required')
    try:
        request = json.loads(request_bytes, object_pairs_hook=_unique_fields)
        if str(UUID(request_id)) != request_id:
            raise ReleaseDenied('canonical request ID required')
        scope = {
            'schema': 2, 'mr_iid': mr_iid, 'request_id': request_id,
            'approval_build_number': build_number, 'project_id': policy.project_id,
            'repository': policy.repository, 'default_branch': policy.default_branch,
            'config_revision': policy.config_revision, 'delivery_policy_digest': policy.digest,
            'eligible_approver': policy.approver, 'environment': policy.environment,
            'approval_job': policy.approval_job, 'validation_job': policy.validation_job,
            'automatic_proceed': False,
        }
        if any(type(request.get(key)) is not type(value) or request[key] != value
               for key, value in scope.items()):
            raise ReleaseDenied('approval request differs from the registered delivery policy')
        for key, pattern in (
            ('merged_sha', '[0-9a-f]{40}'), ('bundle_sha256', '[0-9a-f]{64}'),
            ('image_id', 'sha256:[0-9a-f]{64}'),
        ):
            if not isinstance(request[key], str) or not re.fullmatch(pattern, request[key]):
                raise ReleaseDenied('invalid approval request value: ' + key)
        values = {
            'PROJECT_ID': policy.project_id, 'REPOSITORY': policy.repository,
            'DEFAULT_BRANCH': policy.default_branch, 'POLICY_DIGEST': policy.digest,
            'JOB_NAME': policy.approval_job, 'BUILD_NUMBER': build_number,
            'ENVIRONMENT': policy.environment, 'APPROVER': policy.approver,
            'MERGED_SHA': request['merged_sha'], 'BUNDLE_SHA256': request['bundle_sha256'],
            'IMAGE_ID': request['image_id'], 'REQUEST_ID': request_id,
            'REQUEST_SHA256': hashlib.sha256(request_bytes).hexdigest(),
        }
        return re.sub(r'@([A-Z0-9_]+)@', lambda match: str(values[match[1]]), template)
    except ReleaseDenied:
        raise
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise ReleaseDenied('invalid approval render inputs') from exc
