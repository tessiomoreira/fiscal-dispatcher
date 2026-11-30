from fiscal_spike.products.nfse.fiscal_service import NfseFiscalService


class DurableNfseService(NfseFiscalService):
    def resend(self, context, document_id, certificate):
        status = self.store.base._rpc("fiscal_dispatcher_status", context.tenant_id,
            context.cnpj, self.settings.fiscal_environment, document_id)
        if status:
            from fiscal_spike.products.nfse.ports import NfseConflict
            raise NfseConflict("nfse_async_resend_requires_review")
        return super().resend(context, document_id, certificate)

    def document(self, context, document_id):
        result = super().document(context, document_id)
        status = self.store.base._rpc("fiscal_dispatcher_status", context.tenant_id,
            context.cnpj, self.settings.fiscal_environment, document_id)
        if status:
            result["processamento"] = status["processamento"]
            result["documentos_disponiveis"] = status["documentos_disponiveis"]
        return result
