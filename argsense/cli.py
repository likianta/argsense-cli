import inspect
import re
import sys
import types
import typing as tp
from textwrap import dedent

import neoprint as np

from . import config
from .parser import Argv
from .parser import FuncInfo
from .parser import ParamType
from .parser import parse_argstring
from .parser import parse_argv
from .parser import parse_docstring
from .parser import parse_function
from .parser.args_parser import exceptions as e
from .parser.args_parser.argv import report


class T:
    _FunctionId = int
    _ParamName = str
    _ParamType = ParamType

    # the argument accepted by `cli.run_group(...)`.
    #   {<group_name>: (<func>, <func>, ...)}
    #   {<group_name>: {<cmd_name>: <func>, ...}}
    CommandGroups = tp.Dict[
        str, tp.Union[tp.Iterable[tp.Callable], tp.Dict[str, tp.Callable]]
    ]
    # TODO: use 'grp', 'cmd' instead?
    CommandType = tp.Literal['group', 'command']
    # the resolved group structure: [(<group_name>, [<cmd_name>, ...]), ...].
    # it is only used to render the help interface (see `render_functions`).
    GroupStructure = tp.List[tp.Tuple[str, tp.List[str]]]
    Func = tp.TypeVar('Func', bound=tp.Callable)
    FuncInfo = FuncInfo
    Mode = tp.Literal['cli', 'gui', 'tui']
    RenderMode = tp.Literal['auto', 'cli', 'gui', 'tui']

    CommandsCollect = tp.Dict[_FunctionId, FuncInfo]
    # the argument accepted by `cli.run(...)`: a single function, a sequence
    # of functions, `{'cmd_name': func}` (custom names), or `{group_name:
    # (func, ...)}` / `{group_name: {'cmd_name': func}}` (grouped).
    Entrance = tp.Union[Func, tp.Dict[str, tp.Any], tp.Iterable[Func], None]

    # the argument accepted by `cli.run_group(...)`.
    #   {<group_name>: (<func>, <func>, ...)}
    #   {<group_name>: {<cmd_name>: <func>, ...}}
    CommandGroups = tp.Dict[
        str, tp.Union[tp.Iterable[tp.Callable], tp.Dict[str, tp.Callable]]
    ]

    # the resolved group structure: [(<group_name>, [<cmd_name>, ...]), ...].
    # it is only used to render the help interface (see `render_functions`).
    GroupStructure = tp.List[tp.Tuple[str, tp.List[str]]]


# matches a docstring that reuses another command's parameter description.
# for example: "see `@foo:name`" (case-insensitive on the leading letter,
# with an optional trailing period after the closing backtick). names are
# written the python way, with underscores: "bump_version", not
# "bump-version" -- the latter is only how the command line spells it.
_ARGDOC_REF_PATTERN = re.compile(r'[Ss]ee\s+`@(\w+):(\w+)`\.?')

# special values that select the interface at run time; they are read from
# `sys.argv`, and they win over the `mode` argument of `cli.run(...)`.
# A mode that can be shown in two ways has a token for each, and the token
# carries the option that tells them apart:
#   ':tui' / ':itui'  a full screen tui / an inline one (`inline`)
#   ':gui' / ':guiw'  a gui in its own window / one served for a browser tab
#                     (`window`)
# The `w` follows the convention of `pythonw`: it means "windowless", not
# "window". A window is what a user usually wants from a gui, so the plain
# spelling gets it and the one without it is the exception.
_MODE_TOKENS: tp.Dict[str, tp.Tuple[T.Mode, tp.Dict[str, tp.Any]]] = {
    ':cli': ('cli', {}),
    ':gui': ('gui', {'window': True}),
    ':guiw': ('gui', {'window': False}),
    ':itui': ('tui', {'inline': True}),
    ':tui': ('tui', {'inline': False}),
}

# tokens that ask for the help interface. when they appear in the command
# line, the tui / gui modes fall back to the plain cli help instead of
# opening the form (see `run_tui`).
_HELP_REQUEST_TOKENS: tp.Tuple[str, ...] = (':h', ':help', '-h', '--help')

# what a desktop launcher tells the app, on the command line. a windows
# shortcut can pass arguments but cannot set environment variables, so the
# launcher's settings have to travel this way. the prefix keeps them out of
# the command's own parameter space, and they are taken off the line before
# the command ever sees it.
_LAUNCHER_PREFIX = '--argsense-'
_LAUNCHER_OPTIONS: tp.Tuple[str, ...] = (
    'port',
    'window-size',
    'window-title',
    'window-icon',
    'log',
)

# the port a gui app is served on when the caller names no other.
DEFAULT_GUI_PORT = 2026


def _take_launcher_options(argv: Argv) -> tp.Tuple[Argv, tp.Dict[str, str]]:
    """
    Split the launcher's options off the command line.

    They are consumed here rather than by the command parser, so a launcher
    can hand its settings to an app whose commands know nothing about them.
    Returns the remaining arguments, and the options keyed by name (without
    the prefix).
    """
    options: tp.Dict[str, str] = {}
    kept: tp.List[str] = []
    args = list(argv.args)
    index = 0
    while index < len(args):
        arg = args[index]
        name = (
            arg[len(_LAUNCHER_PREFIX) :]
            if arg.startswith(_LAUNCHER_PREFIX)
            else ''
        )
        if name in _LAUNCHER_OPTIONS:
            if index + 1 >= len(args):
                raise ValueError('{} needs a value.'.format(arg))
            options[name] = args[index + 1]
            index += 2
        else:
            kept.append(arg)
            index += 1
    return Argv(argv.launcher, argv.target, tuple(kept)), options


class CommandLineInterface:
    def __init__(self, name: tp.Optional[str] = None) -> None:
        self.name = name
        self.commands: T.CommandsCollect = {}
        self._cname_2_func = {}

    def __call__(self, func: T.Func) -> T.Func:
        """
        use this as decorator, to add a command.
        this is simpler than `@cli.cmd()`:
            A:
                @cli
                def foo():
                    ...
            B:
                @cli.cmd()
                def foo():
                    ...
        """
        self.add_cmd(func)
        return func

    # --------------------------------------------------------------------------

    def add_cmd(
        self,
        func: T.Func,
        name: str = '',
        transfer_help: bool = False,
        rich: tp.Optional[bool] = None,
    ) -> None:
        if name:
            assert not name.startswith('-')

        from .converter import name_2_cname

        # a custom name goes through the same conversion as a function name:
        # the command line speaks one dialect ("bump-version"), whichever
        # spelling the caller registered ("bump_version" too).
        cmd_name = name_2_cname(name) if name else name_2_cname(func.__name__)

        if (cmd_name in self._cname_2_func) and (new := func) is not (
            old := self._cname_2_func[cmd_name]
        ):
            if config.WARN_IF_DUPLICATE_COMMANDS_OVERRIDDEN:
                np.show(
                    ':v6pr',
                    f'duplicate command name: {cmd_name}',
                    f'the recorded function is: {old}',
                    f'the incoming function is: {new}',
                    '[yellow dim]the recorded one is kept.[/]'
                    if config.OVERWRITTEN_SCHEME == 'first'
                    else '[yellow dim]the incoming one is used.[/]',
                )
            if config.OVERWRITTEN_SCHEME == 'first':
                return

        self._cname_2_func[cmd_name] = func

        func_info = parse_function(func, fallback_type=config.FALLBACK_TYPE)
        docs_info = parse_docstring(func.__doc__ or '', func_info)

        func_info.target = func
        func_info.name = cmd_name
        func_info.transfer_help = transfer_help  # FIXME: temp solution
        func_info.use_rich_markup = rich
        func_info.fill_docs_info(docs_info)

        self.commands[id(func)] = func_info

    # --------------------------------------------------------------------------
    # doc references

    def resolve_doc_references(self) -> None:
        """
        Resolve the parameter (and function) descriptions that reference another
        command's documentation, so that docstrings can be reused across
        commands.

        The reference is written as "see `@<cmd>:<param>`" and will be replaced
        by the target parameter's description. for example:
            def foo(name: str):
                '''
                params:
                    name: the leader's name.
                '''

            def bar(name: str):
                '''
                params:
                    name: see `@foo:name`
                '''

        After resolution, `bar`'s `name` description becomes "the leader's
        name.".

        Both names are written the python way, with underscores. A command's
        `name` is its command line spelling ("bump-version"), while the
        docstring keeps the function's own name ("bump_version"), so the
        lookup accepts both; the reference itself is still
        `@bump_version:new_version`.

        Note:
            - References are resolved lazily and only once per command, so the
              registration order of commands does not matter.
            - Unresolved references (e.g. a non-existent command or parameter)
              are left as-is.
        """
        # a command is registered under its command line name, which turns
        # underscores into hyphens ("bump_version" -> "bump-version"), while
        # a docstring refers to it by the python name. index both spellings.
        lookup: tp.Dict[str, T.FuncInfo] = {}
        for func_info in self.commands.values():
            lookup[func_info.name] = func_info
            python_name = getattr(func_info.target, '__name__', '')
            if python_name:
                lookup.setdefault(python_name, func_info)
        resolved: tp.Set[int] = set()

        def resolve_text(text: str, stack: tp.Set[int]) -> str:
            def replace(m: 're.Match[str]') -> str:
                target = lookup.get(m.group(1))
                if target is None:
                    return m.group(0)
                resolve_func(target, stack)
                param = target.get_param(m.group(2))
                if param is None:
                    return m.group(0)
                return param['desc']

            return _ARGDOC_REF_PATTERN.sub(replace, text)

        def resolve_func(func_info: T.FuncInfo, stack: tp.Set[int]) -> None:
            key = id(func_info)
            if key in resolved or key in stack:  # avoid cycle and rework
                return
            stack.add(key)

            if _ARGDOC_REF_PATTERN.search(func_info.desc):
                func_info.desc = resolve_text(func_info.desc, stack)
            for args_info in (
                func_info.args0,
                func_info.args1,
                func_info.args2,
                func_info.args3,
                func_info.args4,
            ):
                for param in args_info.values():
                    if _ARGDOC_REF_PATTERN.search(param['desc']):
                        param['desc'] = resolve_text(param['desc'], stack)

            stack.discard(key)
            resolved.add(key)

        for func_info in self.commands.values():
            resolve_func(func_info, set())

    # --------------------------------------------------------------------------
    # decorators

    def cmd(
        self,
        name: str = '',
        transfer_help: bool = False,
        rich: tp.Optional[bool] = None,
    ) -> tp.Callable[[T.Func], T.Func]:
        """
        Usage:
            from argsense import cli
            @cli
            def foo(...):
                ...

        Args:
            name: the command name. if not given, the function name is used.
            transfer_help: whether to pass `-h` / `:help` down to the function.
            rich: whether to parse rich markup (bbcode-like) in the function's
                docstring. `None` follows `config.USE_RICH_MARKUP`.
        """

        def decorator(func: T.Func) -> T.Func:
            self.add_cmd(func, name, transfer_help, rich=rich)
            return func

        return decorator

    # --------------------------------------------------------------------------
    # run

    def prepare_entrance(
        self, entrance: T.Entrance, caller_frame: types.FrameType
    ) -> tp.Optional[T.Func]:
        """
        Register the commands carried by `entrance` (and, when it is `None`,
        scan `caller_frame` for public functions), then tell whether a single
        function should be used as the only entrance.
        """
        return self._prepare_entrance(entrance, caller_frame)[0]

    def _prepare_entrance(
        self, entrance: T.Entrance, caller_frame: types.FrameType
    ) -> tp.Tuple[tp.Optional[T.Func], tp.Optional['T.GroupStructure']]:
        """
        Same as `prepare_entrance`, and also return the group structure when
        `entrance` is given in the grouped dict form.
        """
        if entrance is None:
            # only scan when nothing was registered explicitly, so that the
            # `@cli` / `cli.add_cmd(...)` style keeps its exact behavior.
            if not self.commands:
                self._scan_frame(caller_frame)
            return None, None

        if callable(entrance):
            self._add_cmd_if_new(entrance)
            return entrance, None

        if isinstance(entrance, dict):
            if all(callable(x) for x in entrance.values()):
                # `{'cmd': func, ...}`: custom command names.
                for name, func in entrance.items():
                    self._add_cmd_if_new(func, name)
                return None, None

            # grouped form: `{'group': (func, ...)}` or
            # `{'group': {'cmd': func, ...}}`. A plain function mixed in with
            # the groups stays a top-level command (listed as "ungrouped").
            groups: tp.Dict[str, tp.Any] = {}
            for name, value in entrance.items():
                if callable(value):
                    self._add_cmd_if_new(value, name)
                else:
                    groups[name] = value
            return None, self._add_command_groups(groups)

        for func in entrance:
            self._add_cmd_if_new(func)
        return None, None

    def resolve_commands(
        self, entrance: T.Entrance, caller_frame: types.FrameType
    ) -> tp.List[T.FuncInfo]:
        """
        Resolve `entrance` into the list of commands it carries, in
        registration order. The tui / gui interfaces use it.
        """
        func_infos, _ = self._resolve_commands_and_groups(
            entrance, caller_frame
        )
        return func_infos

    def _resolve_commands_and_groups(
        self, entrance: T.Entrance, caller_frame: types.FrameType
    ) -> tp.Tuple[tp.List[T.FuncInfo], tp.Optional['T.GroupStructure']]:
        """
        Resolve `entrance` into its commands, and the group structure if it
        was given in the grouped dict form.
        """
        preset_func, groups = self._prepare_entrance(entrance, caller_frame)
        self.resolve_doc_references()

        if preset_func is not None:
            return [self.commands[id(preset_func)]], groups
        return list(self.commands.values()), groups

    def resolve_single_command(
        self, entrance: T.Entrance, caller_frame: types.FrameType
    ) -> T.FuncInfo:
        """
        Resolve `entrance` into the info of exactly one command. The tui / gui
        interfaces use it, since they can only present a single command.
        """
        funcs = self.resolve_commands(entrance, caller_frame)
        if len(funcs) != 1:
            raise RuntimeError(
                'this interface works on exactly one command, but '
                '{} were given: {}'.format(
                    len(funcs), ', '.join(f.name for f in funcs)
                )
            )
        return funcs[0]

    def run(
        self,
        entrance: T.Entrance = None,
        mode: T.Mode = 'cli',
        **kwargs: tp.Any,
    ) -> tp.Any:
        """
        Run the interface.

        Usage:
            cli.run()             # scan the caller's module and expose every
                                  # public function as a command.
            cli.run(foo)          # use `foo` as the only entrance.
            cli.run((foo, bar))   # expose `foo` and `bar` as commands.
            cli.run({'foo': foo, 'baring': bar})  # dict form, custom names.
            cli.run({'app': (foo, bar), 'debug': (baz,)})  # grouped dict form.

        params:
            mode:
                'cli' (default), 'gui' or 'tui'.
            **kwargs:
                options for the given mode.
                    - cli: `transport_help`
                    - gui: `window`, `port`, `title`
                    - tui: `inline`

        Note:
            Using `@cli` / `cli.add_cmd(...)` is optional: any function passed
            here is registered on the fly, and a bare `cli.run()` scans the
            caller's module (only when nothing was registered explicitly).

            The command line can override the mode: `:cli`, `:gui` / `:guiw`
            (a native window / a browser tab) or `:tui` / `:itui` (a full
            screen / an inline form) in `sys.argv` wins over the `mode`
            argument, and brings the option that goes with it. The token is
            removed from the arguments.
        """
        config.apply_changes()

        argv = Argv.from_sys_argv()
        token = next((x for x in argv.args if x in _MODE_TOKENS), None)
        if token is not None:
            # drop every mode token, not just the first one: a launcher may
            # append its own `:gui` after the one the user gave, and the
            # leftover would otherwise reach the command's parser.
            argv = Argv(
                argv.launcher,
                argv.target,
                tuple(x for x in argv.args if x not in _MODE_TOKENS),
            )
            mode, options = _MODE_TOKENS[token]
            kwargs.update(options)

        argv, launcher_options = _take_launcher_options(argv)

        if mode == 'cli':
            preset_func, group_structure = self._prepare_entrance(
                entrance, sys._getframe(1)
            )
            return self.exec_argv(
                argv=argv,
                preset_func=preset_func,
                transport_help=kwargs.get('transport_help', False),
                group_structure=group_structure,
            )

        if mode == 'tui':
            return self.run_tui(
                entrance,
                sys._getframe(1),
                inline=kwargs.get('inline', False),
                argv=argv,
            )

        if mode == 'gui':
            kwargs['options'] = launcher_options
            return self.run_gui(entrance, sys._getframe(1), argv=argv, **kwargs)

        raise NotImplementedError(
            'the [{}] mode is not implemented yet.'.format(mode)
        )

    def run_gui(
        self,
        entrance: T.Entrance,
        caller_frame: types.FrameType,
        argv: tp.Optional[Argv] = None,
        **kwargs: tp.Any,
    ) -> tp.Any:
        """
        Run the gui interface on the commands carried by `entrance`.

        Every registered command gets a pane of its own, and the Run button
        calls the one on show with the values the form holds. The app keeps
        running, so there is no "run and exit" here: what the target function
        prints is captured by the log panel (see `renderer.gui.run_form`).

        params:
            kwargs: options for the form, passed to `renderer.gui.run_form`:
                `window` (open a native window instead of serving the form
                for a browser tab), `port`, `title`.
        """
        func_infos, groups = self._resolve_commands_and_groups(
            entrance, caller_frame
        )
        return self._run_gui_form(
            func_infos, argv=argv, groups=groups, **kwargs
        )

    def _run_gui_form(
        self,
        func_infos: tp.List['T.FuncInfo'],
        argv: tp.Optional[Argv],
        groups: tp.Optional['T.GroupStructure'] = None,
        **kwargs: tp.Any,
    ) -> tp.Any:
        """
        Open the gui form on `func_infos`.

        When `groups` is given, the commands are listed in a sidebar instead
        of the tab bar - see `run_group`.
        """
        if argv is None:
            argv = Argv.from_sys_argv()

        if any(x in _HELP_REQUEST_TOKENS for x in argv.args):
            single = len(func_infos) == 1 and not groups
            return self.exec_argv(
                argv,
                preset_func=func_infos[0].target if single else None,
                group_structure=groups,
            )

        from .renderer.gui import run_form

        return run_form(func_infos, groups=groups, argv=argv, **kwargs)

    def run_tui(
        self,
        entrance: T.Entrance,
        caller_frame: types.FrameType,
        inline: bool = False,
        argv: tp.Optional[Argv] = None,
    ) -> tp.Any:
        """
        Run the tui interface on the commands carried by `entrance`.

        Every registered command gets its own tab in the form. When the user
        presses "Run and exit", the assembled command line is handed back to
        this interface and executed through the cli path (see `exec_argv`), so
        that the target function's prints go to the real console.

        Note:
            A help request (-h / :help / ...) does not start the form: it is
            forwarded to the cli path, which renders the usual help interface.
        """
        func_infos, groups = self._resolve_commands_and_groups(
            entrance, caller_frame
        )
        if argv is None:
            argv = Argv.from_sys_argv()
        return self._run_tui_form(
            func_infos, inline=inline, argv=argv, groups=groups
        )

    def _run_tui_form(
        self,
        func_infos: tp.List['T.FuncInfo'],
        inline: bool,
        argv: tp.Optional[Argv],
        groups: tp.Optional['T.GroupStructure'] = None,
    ) -> tp.Any:
        """
        Open the form on `func_infos`.

        When `groups` is given, the commands are listed in a sidebar instead of
        the tab bar - see `run_group` and `renderer.tui.run_form`.
        """
        if argv is None:
            argv = Argv.from_sys_argv()

        if any(x in _HELP_REQUEST_TOKENS for x in argv.args):
            single = len(func_infos) == 1 and not groups
            return self.exec_argv(
                argv,
                preset_func=func_infos[0].target if single else None,
                group_structure=groups,
            )

        from .renderer.tui import CliRunRequest
        from .renderer.tui import run_form

        single = len(func_infos) == 1

        def cli_runner(request: CliRunRequest) -> tp.Any:
            if single:
                tokens = request.tokens
                preset_func = func_infos[0].target
            else:
                tokens = (request.command, *request.tokens)
                preset_func = None
            return self.exec_argv(
                Argv(argv.launcher, argv.target, tokens),
                preset_func=preset_func,
            )

        return run_form(
            func_infos,
            inline=inline,
            argv=argv,
            cli_runner=cli_runner,
            groups=groups,
        )

    def run_group(
        self,
        groups: 'T.CommandGroups',
        mode: T.Mode = 'cli',
        transport_help: bool = False,
        **kwargs: tp.Any,
    ) -> tp.Any:
        """
        Run the interface with commands organized into groups.

        Usage:
            cli.run_group({
                'app': (install, upgrade, run),
                'debug': (doctor,),
            })

            # dict form, with custom command names.
            cli.run_group({
                'app': {'install': install, 'upgrade': upgrade},
                'debug': {'baz': baz},
            })

        params:
            mode:
                'cli' (default), 'gui' or 'tui'.
                    - cli: `transport_help`
                    - gui: `window`, `port`, `title`
                    - tui: `inline`
            transport_help:
                passed to the cli interface.

        Note:
            The command line works exactly like `cli.run(...)`: every command
            is invoked by its own name (the group name is NOT part of the
            command line). The only difference is the interface: the cli shows
            the commands as a tree grouped by their group names, the tui and
            the gui list them in a sidebar.

            The mode can be overridden on the command line by `:cli`, `:gui`,
            `:guiw`, `:tui` or `:itui`, the same as `cli.run(...)`.
        """
        config.apply_changes()
        group_structure = self._add_command_groups(groups)

        argv = Argv.from_sys_argv()
        token = next((x for x in argv.args if x in _MODE_TOKENS), None)
        if token is not None:
            # see `run`: every mode token goes, not only the chosen one.
            argv = Argv(
                argv.launcher,
                argv.target,
                tuple(x for x in argv.args if x not in _MODE_TOKENS),
            )
            mode, options = _MODE_TOKENS[token]
            kwargs.update(options)

        argv, launcher_options = _take_launcher_options(argv)

        if mode == 'cli':
            return self.exec_argv(
                argv=argv,
                transport_help=transport_help,
                group_structure=group_structure,
            )

        if mode == 'tui':
            return self._run_tui_form(
                list(self.commands.values()),
                inline=kwargs.get('inline', False),
                argv=argv,
                groups=group_structure,
            )

        if mode == 'gui':
            kwargs['options'] = launcher_options
            return self._run_gui_form(
                list(self.commands.values()),
                argv=argv,
                groups=group_structure,
                **kwargs,
            )

        raise NotImplementedError(
            'the [{}] mode is not implemented yet.'.format(mode)
        )

    def _add_command_groups(
        self, groups: 'T.CommandGroups'
    ) -> 'T.GroupStructure':
        """
        Register every command carried by `groups`, and return the group
        structure to be rendered by the help interface.
        """
        structure: T.GroupStructure = []

        for group_name, members in groups.items():
            pairs: tp.List[tp.Tuple[str, tp.Callable]]
            if isinstance(members, dict):
                pairs = list(
                    tp.cast('tp.Dict[str, tp.Callable]', members).items()
                )
            else:
                pairs = [
                    ('', func)
                    for func in tp.cast('tp.Iterable[tp.Callable]', members)
                ]

            cmd_names: tp.List[str] = []
            for name, func in pairs:
                self._add_cmd_if_new(func, name)
                # the actual name is used, since a command may have been
                # registered earlier (e.g. by `@cli.cmd(name=...)`).
                cmd_names.append(self.commands[id(func)].name)

            structure.append((group_name, cmd_names))

        return structure

    def _scan_frame(self, frame: types.FrameType) -> None:
        """
        Register every public function that is defined in the caller's module,
        so that a bare `cli.run()` is enough to build a multi-command CLI.
        """
        module_name = frame.f_globals.get('__name__')
        for name, obj in frame.f_locals.items():
            if name.startswith('_'):
                continue
            if not inspect.isfunction(obj):
                continue
            if obj.__module__ != module_name:
                continue
            self._add_cmd_if_new(obj)

    def _add_cmd_if_new(self, func: T.Func, name: str = '') -> None:
        if id(func) in self.commands:
            # it was already added by `@cli` / `cli.add_cmd(...)`.
            return
        self.add_cmd(func, name)

    def wrap(self, func: T.Func) -> tp.Callable[[], tp.Any]:
        """
        Wrap a function into a zero-argument callable, which reads parameters
        from `sys.argv` when being called.

        Note:
            - It is a simplified (and composable) version of `cli.run(func)`.
            - If `-h` / `:help` is given, the help interface is rendered and the
              target function is NOT called (returns `None`).
            - Argument parsing errors are reported and cause a `SystemExit`, the
              same as other argsense entry points.
        """
        config.apply_changes()

        func_info = parse_function(func, fallback_type=config.FALLBACK_TYPE)
        docs_info = parse_docstring(func.__doc__ or '', func_info)
        func_info.target = func
        func_info.fill_docs_info(docs_info)

        front_matter = {
            'args': {k: v['ctype'] for k, v in func_info.args.items()},
            'kwargs': {
                k: v['ctype'] for k, v in func_info.extended_kwargs.items()
            },
            'index': func_info.cname_2_name,
        }

        def wrapped() -> tp.Any:
            argv = Argv.from_sys_argv()
            result = parse_argv(
                argv,
                mode='command',
                front_matter=front_matter,  # type: ignore
                implicit_help=False,  # treat "no arguments" as a real error
            )
            assert result is not None

            if result['kwargs'].get(':help'):
                from . import renderer

                renderer.render_function_parameters(
                    argv, func_info, show_func_name_in_title=False
                )
                return None

            _args, _kwargs = result['args'].values(), result['kwargs']
            return func(*_args, **_kwargs)

        return wrapped

    def exec_argv(
        self,
        argv: Argv,
        preset_func: tp.Optional[T.Func] = None,
        transport_help: bool = False,
        group_structure: tp.Optional['T.GroupStructure'] = None,
        _loop_verbose: bool = True,
    ) -> tp.Optional[tp.Any]:
        self.resolve_doc_references()

        cli_help_form: T.CommandType
        # func_info: T.FuncInfo
        func_info: tp.Optional[T.FuncInfo]

        single_func_entrance = bool(preset_func)
        cli_help_form = 'command' if preset_func else 'group'  # noqa

        func: tp.Optional[tp.Callable]
        if preset_func:
            func = preset_func
        else:
            name = argv.possible_function
            if name:
                func = self._cname_2_func.get(name)
                if func is None:
                    # the first bare word is read as a command name. when it
                    # names no command, say so -- with a suggestion when
                    # there is a near match -- instead of raising a KeyError.
                    # the message echoes what was typed, while the lookup
                    # above used the command line spelling.
                    offset = next(
                        i
                        for i, arg in enumerate(argv.args)
                        if not arg.startswith(('_', '-'))
                    )
                    index = argv.argx + offset
                    report(
                        index,
                        str(
                            e.FunctionNotFound(
                                index, argv.args[offset], self._cname_2_func
                            )
                        ),
                    )
                    return None
            else:
                func = None

        func_info = tp.cast(T.FuncInfo, func and self.commands[id(func)])

        from . import renderer

        try:
            result = parse_argv(
                argv,
                mode=cli_help_form,
                front_matter={
                    'args': {
                        k: v['ctype']
                        for k, v in (
                            {} if func_info is None else func_info.args
                        ).items()
                    },
                    'kwargs': {
                        k: v['ctype']
                        for k, v in (
                            FuncInfo.GLOBAL_KWARGS
                            if func_info is None
                            else func_info.extended_kwargs
                        ).items()
                    },
                    'index': (
                        FuncInfo.GLOBAL_CNAME_2_NAME
                        if func_info is None
                        else func_info.cname_2_name
                    ),
                },
                raise_on_error=True,
            )
        except e.InsufficientArguments:
            # a bare command name (`python main.py foo`) means "tell me how
            # to call it", so show the help page instead of a panel about
            # the arguments that are missing.
            if func_info is None:
                raise
            renderer.render_function_parameters(
                argv,
                func_info,
                show_func_name_in_title=not single_func_entrance,
            )
            return
        except e.ArgvParsingFailed as err:
            # what `parse_argv` does by default: point at the offending
            # element, then exit with a failure code.
            report(err.index, str(err))
            return
        assert result

        if result['command']:
            func = self._cname_2_func[result['command']]
            if func:
                func_info = self.commands[id(func)]

        def get_help_option(
            consider_transport_action: bool = False,
        ) -> tp.Tuple[bool, bool]:
            """
            return: (has_help, is_explicit)
            """
            has_help = ':help' in result['kwargs']
            is_explicit = result['kwargs'][':help'] if has_help else False

            if is_explicit:
                if consider_transport_action:
                    return False, True
                else:
                    return True, True
            else:
                if has_help:
                    return True, False
                else:
                    return False, False

        if func:
            has_help, is_explicit = get_help_option(
                # FIXME: `consider_transport_action` need redesign.
                # consider_transport_action=(
                #     '**' in func_info.kwargs
                #     and func_info.transfer_help
                # )
            )
            if has_help and not transport_help:
                renderer.render_function_parameters(
                    argv,
                    self.commands[id(func)],
                    show_func_name_in_title=not single_func_entrance,
                )
            else:
                enter_func_loop = result['kwargs'].pop(':loop', False)
                _args, _kwargs = result['args'].values(), result['kwargs']
                try:
                    # noinspection PyCallingNonCallable
                    out = func(*_args, **_kwargs)
                except Exception:
                    if has_help and transport_help:
                        renderer.render_function_parameters(
                            argv,
                            self.commands[id(func)],
                            show_func_name_in_title=not single_func_entrance,
                        )
                        return
                    else:
                        raise
                if enter_func_loop:
                    flag = _loop_verbose
                    while True:
                        if flag:
                            np.show(
                                dedent(
                                    """
                                    argsense func-loop mode:
                                        1) input new args to rerun the function;
                                        2) input empty (just press enter) to -
                                        rerun function with last-time args;
                                        3) input underscore ("_") to rerun -
                                        function with original args (i.e. read -
                                        from `sys.argv`);
                                        4) input "exit" or ":q" to quit the -
                                        loop;
                                    """
                                )
                                .replace(' -\n    ', ' ')
                                .rstrip(),
                                ':v1',
                            )
                            flag = False
                        cmd = input('[argsense] input command here: ').strip()

                        if cmd == 'exit' or cmd == ':q':
                            break
                        elif cmd == '':
                            try:
                                # noinspection PyCallingNonCallable
                                out = func(*_args, **_kwargs)
                            except Exception:
                                np.show(':e')
                        else:
                            if cmd == '_':
                                new_argv = Argv.from_sys_argv()
                                assert ':loop' in new_argv.args
                            else:
                                try:
                                    new_args = parse_argstring(cmd)
                                except Exception:
                                    np.show(':e')
                                    continue
                                else:
                                    new_args.append(':loop')
                                new_argv = Argv(
                                    argv.launcher,
                                    argv.target,
                                    new_args,  # type: ignore
                                )
                            return self.exec_argv(
                                argv=new_argv,
                                preset_func=func,
                                _loop_verbose=False,
                            )
                return out
        else:
            # no command was named (a bare `python main.py`, or `-h`): show
            # the command list.
            renderer.render_functions(
                argv, self.commands.values(), group_structure
            )


cli = CommandLineInterface(name='argsense-cli')
