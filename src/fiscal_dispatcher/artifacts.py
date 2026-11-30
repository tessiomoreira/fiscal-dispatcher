from __future__ import annotations

import hashlib
import re

from fiscal_spike.neon_nfse_store import NeonNfseStore

SIGNED_REFERENCE = re.compile(r"nfse/[0-9a-f-]{36}/dispatch/[0-9a-f]{64}/dps\.xml")


class DurableNfseStore(NeonNfseStore):
    def put_signed(self, run_id, signed):
        # Content-addressed: a late worker cannot overwrite another attempt's DPS.
        digest = hashlib.sha256(signed).hexdigest()
        reference = f"nfse/{run_id}/dispatch/{digest}/dps.xml"
        if not SIGNED_REFERENCE.fullmatch(reference):
            raise ValueError("invalid signed reference")
        self.base._s3.put_object(Bucket=self.base.settings.object_storage_bucket,
            Key=reference, Body=signed, ContentType="application/xml", Metadata={"sha256": digest})
        return reference

    def read_artifact(self, reference):
        if not SIGNED_REFERENCE.fullmatch(reference or ""):
            return super().read_artifact(reference)
        body = self.base._s3.get_object(Bucket=self.base.settings.object_storage_bucket, Key=reference)["Body"]
        try:
            data = body.read()
        finally:
            body.close()
        if hashlib.sha256(data).hexdigest() != reference.split("/")[-2]:
            raise ValueError("signed artifact hash mismatch")
        return data
