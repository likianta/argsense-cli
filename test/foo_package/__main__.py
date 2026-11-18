from argsense import cli

from .foo import bump_version
from .foo import hello

# python -m test.foo_package -h
# python -m test.foo_package hello -h
# python -m test.foo_package bump_version -h
cli.run({'hello': hello, 'bump_version': bump_version})
