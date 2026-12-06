from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = 'Run the personal-blog MCP server over stdio (use through Tailscale SSH).'

    def handle(self, *args, **options):
        from blogs import mcp_publishing as publishing
        from blogs.mcp_server import create_server

        try:
            publishing.personal_blog()
        except ValueError as exc:
            raise CommandError(str(exc)) from exc

        create_server().run(transport='stdio')
