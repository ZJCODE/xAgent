"""Built-in messaging channel wiring. SDKs load only when their channel starts."""


def _weixin(agent, config, root):
    from .weixin import WeixinAdapter, WeixinAdapterConfig
    from ..interfaces.cli.channels import weixin_config

    return WeixinAdapter(agent=agent, config=WeixinAdapterConfig.from_dict(weixin_config(config)), runtime_dir=root)


def _feishu(agent, config, root):
    from .feishu.adapter import FeishuAdapter
    from ..interfaces.cli.channels import feishu_config

    return FeishuAdapter(agent, feishu_config(config), root)


MESSAGING_ADAPTERS = {"weixin": _weixin, "feishu": _feishu}
