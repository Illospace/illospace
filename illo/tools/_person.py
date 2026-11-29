"""Find the person from the authenticated run, including a team channel request."""

from illo.db import one


async def run_actor_id(conn, run):
    if not run:
        return None
    if run.get("profile") == "team_channel":
        person = await one(
            conn,
            """SELECT p.id FROM people p JOIN events e
            ON p.key=e.payload->>'task_actor' JOIN runs r ON r.event_id=e.id
            WHERE r.id=%s AND p.active""",
            (run["id"],),
        )
        return person["id"] if person else None
    return run.get("person_id")


async def run_person_id(ctx):
    return await run_actor_id(ctx.conn, ctx.run)
