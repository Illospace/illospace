"""Slack Socket Mode channel."""


async def setup(ctx) -> None:
    from illo.channels.slack.adapter import claim_event, enrich_event
    from illo.channels.slack.connection import setup as connect
    from illo.gateway.events import ChannelPolicy
    from illo.tools.slack import perform_dm, perform_post

    ctx.gateway.register_policy(
        "slack",
        ChannelPolicy(enrich_event=enrich_event, claim_event=claim_event),
    )
    ctx.draft_performers["slack_send_dm"] = perform_dm
    ctx.draft_performers["slack_post_channel"] = perform_post
    from illo.channels.slack.actions import prune
    from illo.channels.slack.tasks import setup as task_setup

    async def prune_actions():
        await prune(ctx)

    ctx.every(3600, prune_actions)
    await task_setup(ctx)
    await connect(ctx)
