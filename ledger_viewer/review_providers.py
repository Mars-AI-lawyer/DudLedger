"""Shared order for specialist review and its preview."""


def provider_order():
    return ('jev', 'deepseek')


def order_description():
    labels = {'jev': 'Jev', 'deepseek': 'DeepSeek Flash'}
    return ' → '.join(labels[key] for key in provider_order())
