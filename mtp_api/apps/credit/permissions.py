from core.permissions import ActionsBasedPermissions


class CreditPermissions(ActionsBasedPermissions):
    actions_perms_map = ActionsBasedPermissions.actions_perms_map.copy()
    actions_perms_map.update({
        'list': ['%(app_label)s.view_%(model_name)s'],
        'retrieve': ['%(app_label)s.view_%(model_name)s'],
        'review': ['%(app_label)s.review_%(model_name)s'],
        'credit': ['%(app_label)s.credit_%(model_name)s'],
        'claim_nomis_credit': ['%(app_label)s.credit_%(model_name)s'],
        'record_nomis_credit_rejection': ['%(app_label)s.credit_%(model_name)s'],
        'release_nomis_credit_claim': ['%(app_label)s.credit_%(model_name)s'],
    })


class PrivateEstateBatchPermissions(ActionsBasedPermissions):
    actions_perms_map = ActionsBasedPermissions.actions_perms_map.copy()
    actions_perms_map.update({
        'list': ['%(app_label)s.view_%(model_name)s'],
        'update': ['%(app_label)s.change_%(model_name)s'],
    })
