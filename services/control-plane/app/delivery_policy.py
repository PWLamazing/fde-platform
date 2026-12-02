"""Server-owned delivery identity; no sample repository or application checks."""
from dataclasses import dataclass,asdict
import hashlib
import json
import re

from .project_catalog import valid_branch, valid_repository


@dataclass(frozen=True)
class DeliveryPolicy:
    project_id: int
    repository: str
    default_branch: str
    environment: str
    approver: str
    approval_job: str
    validation_job: str
    config_revision: int
    enabled: bool=False
    runtime_paths: tuple[str,...]=('dist/',)
    maximum_bundle_bytes: int=32*1024*1024
    maximum_file_bytes: int=4*1024*1024
    maximum_files: int=4096

    def __post_init__(self):
        if (type(self.project_id) is not int or self.project_id<=0
                or type(self.config_revision) is not int or self.config_revision<=0
                or type(self.enabled) is not bool):
            raise ValueError('invalid delivery project identity')
        if not valid_repository(self.repository) or not valid_branch(self.default_branch):
            raise ValueError('invalid delivery repository or branch')
        for value,pattern in ((self.environment,r'[A-Za-z0-9_-]{1,100}'),(self.approver,r'[A-Za-z0-9_.@-]{1,100}'),
                (self.approval_job,r'[A-Za-z0-9_-]{1,120}'),(self.validation_job,r'[A-Za-z0-9_-]{1,120}')):
            if not isinstance(value,str) or not re.fullmatch(pattern,value):
                raise ValueError('invalid delivery configuration')
        if not isinstance(self.runtime_paths,tuple) or not self.runtime_paths:
            raise ValueError('explicit runtime scope required')
        from .patch_validation import canonical_path
        for path in self.runtime_paths:
            canonical_path(path[:-1] if path.endswith('/') else path)
        for limit,maximum in ((self.maximum_bundle_bytes,64*1024*1024),
                              (self.maximum_file_bytes,16*1024*1024),(self.maximum_files,4096)):
            if type(limit) is not int or not 1<=limit<=maximum:
                raise ValueError('delivery artifact bound is invalid')

    @property
    def digest(self):
        return hashlib.sha256(json.dumps(asdict(self),sort_keys=True,separators=(',',':')).encode()).hexdigest()

    def allows(self,path):
        return any(path.startswith(p) if p.endswith('/') else path==p for p in self.runtime_paths)
