import click

from kurashi.oura import oura
from kurashi.zaim import zaim


@click.group(context_settings=dict(help_option_names=["-h", "--help"]))
def main() -> None:
    pass


main.add_command(zaim)
main.add_command(oura)


if __name__ == "__main__":
    main()
