"""Shell completion generator CLI subcommand handler."""

import argparse
import sys

from scansort.cli.args import CliArgs

# Canonical subcommand inventory shared by every generated completion script.
_SUBCOMMANDS: tuple[str, ...] = (
    "watch",
    "file",
    "config",
    "undo",
    "ocr-backfill",
    "rescan",
    "review",
    "check-update",
    "logs",
    "history",
    "stats",
    "memory",
    "help",
    "completion",
)

_SUBCOMMANDS_SPACE = " ".join(_SUBCOMMANDS)
_SUBCOMMANDS_PS = "(" + ", ".join(f"'{name}'" for name in _SUBCOMMANDS) + ")"

_BASH_TEMPLATE = """# Bash completion for scansort
_scansort_completion() {
    local cur prev opts subcommands
    COMPREPLY=()
    cur="${COMP_WORDS[COMP_CWORD]}"
    prev="${COMP_WORDS[COMP_CWORD-1]}"
    subcommands="__SCAN_SORT_SUBCOMMANDS__"

    # The subcommand is the first word that is not a global flag.
    local i=1
    while [ "$i" -lt "$COMP_CWORD" ] && [[ "${COMP_WORDS[i]}" == -* ]]; do i=$((i+1)); done
    if [ "$COMP_CWORD" -eq "$i" ]; then
        COMPREPLY=( $(compgen -W "$subcommands --version -V --help -v --verbose --dry-run --minimized" -- "$cur") )
        return 0
    fi

    case "$prev" in
        --watch-folder|--documents-folder|--documents-root) return 0 ;;
    esac

    case "${COMP_WORDS[i]}" in
        watch)
            opts="--watch-folder --documents-root --dry-run --minimized -v --verbose --help"
            ;;
        file)
            [[ "$cur" == -* ]] || return 0
            opts="--copy -c --dry-run -v --verbose --help"
            ;;
        ocr-backfill)
            [[ "$cur" == -* ]] || return 0
            opts="--dry-run --limit --language -v --verbose --help"
            ;;
        review)
            opts="--gui -g --cli -c --limit -v --verbose --help"
            ;;
        config)
            opts="--show --json --path --get --set --set-key --watch-folder --documents-folder --autostart --context-menu --ocr --ocr-menu --rag-memory --gemini-model --fallback-folder --max-depth --mirror-csv --auto-update --update-check-interval --dry-run -v --verbose --help"
            ;;
        logs)
            opts="-n --lines -f --follow --level --clear -v --verbose --help"
            ;;
        history)
            opts="-n --limit --status -q --search --reverse --json -v --verbose --help"
            ;;
        stats)
            opts="--json -v --verbose --help"
            ;;
        memory)
            opts="--list --forget-folder --clear --rebuild -n --limit --json -v --verbose --help"
            ;;
        rescan)
            opts="--json --doctor -v --verbose --help"
            ;;
        check-update)
            opts="--json -v --verbose --help"
            ;;
        help)
            opts="$subcommands"
            ;;
        completion)
            opts="bash zsh fish powershell"
            ;;
        *)
            opts="-v --verbose --help"
            ;;
    esac

    COMPREPLY=( $(compgen -W "$opts" -- "$cur") )
    return 0
}
complete -o bashdefault -o default -F _scansort_completion scansort
"""

_ZSH_TEMPLATE = """#compdef scansort

_scansort() {
    local -a commands
    commands=(
        'watch:Start background drop folder monitor'
        'file:Directly process and file specified document(s)'
        'config:Manage application settings and secrets'
        'undo:Reverse the last filed document move'
        'ocr-backfill:Retrofit a searchable OCR text layer into filed PDFs'
        'review:Interactively review and file scans needing attention'
        'rescan:Rescan and display Documents folder taxonomy'
        'check-update:Check GitHub Releases for newer ScanSort versions'
        'logs:View, filter, or tail execution logs'
        'history:View and search document filing history'
        'stats:Display aggregate filing metrics and estimated cost'
        'memory:Inspect and control filing memory'
        'help:Show help for a command'
        'completion:Generate shell completion script'
    )

    _arguments -C -A "-*" \\
        '(-V --version)'{-V,--version}'[Show version number]' \\
        '(-v --verbose)'{-v,--verbose}'[Enable verbose debug logging]' \\
        '--dry-run[Simulate actions without moving files]' \\
        '--minimized[Start minimized to tray]' \\
        '1: :->command' \\
        '*:: :->args'

    case $state in
        command)
            _describe -t commands 'scansort command' commands
            ;;
        args)
            case $line[1] in
                watch)
                    _arguments \\
                        '--watch-folder[Override drop folder]:directory:_files -/' \\
                        '--documents-root[Override documents root]:directory:_files -/' \\
                        '--dry-run[Simulate actions without moving files]' \\
                        '--minimized[Start minimized to tray]' \\
                        '(-v --verbose)'{-v,--verbose}'[Enable verbose debug logging]'
                    ;;
                file)
                    _arguments \\
                        '(-c --copy)'{-c,--copy}'[Preserve original file(s)]' \\
                        '--dry-run[Simulate filing without moving files]' \\
                        '*:file:_files'
                    ;;
                config)
                    _arguments \\
                        '--show[Display current configuration]' \\
                        '--json[Output configuration as JSON]' \\
                        '--path[Print configuration file path]' \\
                        '--get[Inspect a setting]:key:' \\
                        '--set[Set a setting]:key: :val:' \\
                        '--set-key[Store Gemini API key]:key:' \\
                        '--watch-folder[Set drop folder]:directory:_files -/' \\
                        '--documents-folder[Set documents folder]:directory:_files -/' \\
                        '--gemini-model[Set default model]:model:(gemini-3.1-flash-lite gemini-3.5-flash-lite)' \\
                        '--fallback-folder[Set fallback review folder]:folder:' \\
                        '--max-depth[Set folder depth]:depth:' \\
                        '--mirror-csv[Toggle mirror CSV]:choice:(enable disable)' \\
                        '--auto-update[Toggle auto-updates]:choice:(enable disable)' \\
                        '--update-check-interval[Update check days]:days:' \\
                        '--dry-run[Toggle dry run]:choice:(enable disable)' \\
                        '--autostart[Toggle auto-start]:choice:(enable disable)' \\
                        '--context-menu[Toggle context menu]:choice:(enable disable)' \\
                        '--ocr[Toggle OCR text layer]:choice:(enable disable)' \\
                        '--ocr-menu[Toggle searchable context menu]:choice:(enable disable)' \\
                        '--rag-memory[Toggle self-improving filing memory]:choice:(enable disable)'
                    ;;
                ocr-backfill)
                    _arguments \\
                        '--dry-run[List OCR candidates only]' \\
                        '--limit[Maximum PDFs]:count:' \\
                        '--language[Tesseract language]:language:' \\
                        '*:file:_files'
                    ;;
                logs)
                    _arguments \\
                        '(-n --lines)'{-n,--lines}'[Lines to show]:count:' \\
                        '(-f --follow)'{-f,--follow}'[Follow log output]' \\
                        '--level[Filter level]:level:(DEBUG INFO WARNING ERROR CRITICAL)' \\
                        '--clear[Clear log file]'
                    ;;
                history)
                    _arguments \\
                        '(-n --limit)'{-n,--limit}'[Limit records]:count:' \\
                        '--status[Filter status]:status:(SUCCESS DUPLICATE FAILED UNDONE COLLISION_RENAMED REVIEWED OCR_BACKFILLED DOCTOR_MERGED DISMISSED)' \\
                        '(-q --search)'{-q,--search}'[Search query]:query:' \\
                        '--reverse[Oldest first]' \\
                        '--json[Output JSON]'
                    ;;
                stats)
                    _arguments '--json[Output JSON]'
                    ;;
                memory)
                    _arguments \
                        '--list[List learned examples]' \
                        '--forget-folder[Forget a folder]:folder:' \
                        '--clear[Clear all learned examples]' \
                        '--rebuild[Rebuild memory from history]' \
                        '(-n --limit)'{-n,--limit}'[Limit examples]:count:' \
                        '--json[Output JSON]'
                    ;;
                rescan)
                    _arguments '--json[Output JSON]' '--doctor[Analyze folder health]'
                    ;;
                check-update)
                    _arguments '--json[Output JSON]'
                    ;;
                review)
                    _arguments \\
                        '(-g --gui)'{-g,--gui}'[Open the review dialog]' \\
                        '(-c --cli)'{-c,--cli}'[Review in the terminal]' \\
                        '--limit[Maximum documents]:count:'
                    ;;
                completion)
                    _arguments '1:shell:(bash zsh fish powershell)'
                    ;;
            esac
            ;;
    esac
}

_scansort "$@"
"""

_FISH_TEMPLATE = """# Fish completion for scansort
set -l commands __SCAN_SORT_SUBCOMMANDS__

complete -c scansort -f -n "not __fish_seen_subcommand_from $commands" -a "watch" -d "Start background drop folder monitor"
complete -c scansort -f -n "not __fish_seen_subcommand_from $commands" -a "file" -d "Directly process and file specified document(s)"
complete -c scansort -f -n "not __fish_seen_subcommand_from $commands" -a "config" -d "Manage application settings and secrets"
complete -c scansort -f -n "not __fish_seen_subcommand_from $commands" -a "undo" -d "Reverse the last filed document move"
complete -c scansort -f -n "not __fish_seen_subcommand_from $commands" -a "ocr-backfill" -d "Retrofit a searchable OCR text layer into filed PDFs"
complete -c scansort -f -n "not __fish_seen_subcommand_from $commands" -a "review" -d "Interactively review scans needing attention"
complete -c scansort -f -n "not __fish_seen_subcommand_from $commands" -a "rescan" -d "Rescan and display Documents folder taxonomy"
complete -c scansort -f -n "not __fish_seen_subcommand_from $commands" -a "check-update" -d "Check GitHub Releases for newer versions"
complete -c scansort -f -n "not __fish_seen_subcommand_from $commands" -a "logs" -d "View, filter, or tail execution logs"
complete -c scansort -f -n "not __fish_seen_subcommand_from $commands" -a "history" -d "View and search document filing history"
complete -c scansort -f -n "not __fish_seen_subcommand_from $commands" -a "stats" -d "Display aggregate filing metrics and cost"
complete -c scansort -f -n "not __fish_seen_subcommand_from $commands" -a "memory" -d "Inspect and control filing memory"
complete -c scansort -f -n "not __fish_seen_subcommand_from $commands" -a "help" -d "Show help for a command"
complete -c scansort -f -n "not __fish_seen_subcommand_from $commands" -a "completion" -d "Generate shell completion script"

complete -c scansort -n "not __fish_seen_subcommand_from $commands" -l version -s V -d "Show program's version number"
complete -c scansort -l verbose -s v -d "Enable verbose debug logging"
complete -c scansort -n "not __fish_seen_subcommand_from $commands" -l dry-run -d "Simulate actions without moving files"
complete -c scansort -n "not __fish_seen_subcommand_from $commands" -l minimized -d "Start minimized to tray"

# Subcommand specific options
complete -c scansort -n "__fish_seen_subcommand_from watch" -l watch-folder -x -a "(__fish_complete_directories)" -d "Override drop folder"
complete -c scansort -n "__fish_seen_subcommand_from watch" -l documents-root -x -a "(__fish_complete_directories)" -d "Override documents root"
complete -c scansort -n "__fish_seen_subcommand_from watch" -l dry-run -d "Simulate actions"
complete -c scansort -n "__fish_seen_subcommand_from watch" -l minimized -d "Start minimized"

complete -c scansort -n "__fish_seen_subcommand_from file" -s c -l copy -d "Preserve original file(s)"
complete -c scansort -n "__fish_seen_subcommand_from file" -l dry-run -d "Simulate filing actions"

complete -c scansort -n "__fish_seen_subcommand_from ocr-backfill" -l dry-run -d "List OCR candidates only"
complete -c scansort -n "__fish_seen_subcommand_from ocr-backfill" -l limit -x -d "Maximum PDFs to process"
complete -c scansort -n "__fish_seen_subcommand_from ocr-backfill" -l language -x -d "Tesseract language code"

complete -c scansort -n "__fish_seen_subcommand_from config" -l show -d "Display current configuration"
complete -c scansort -n "__fish_seen_subcommand_from config" -l json -d "Output configuration as JSON"
complete -c scansort -n "__fish_seen_subcommand_from config" -l path -d "Print configuration path"
complete -c scansort -n "__fish_seen_subcommand_from config" -l get -x -d "Inspect a setting"
complete -c scansort -n "__fish_seen_subcommand_from config" -l set -x -d "Set a setting"
complete -c scansort -n "__fish_seen_subcommand_from config" -l set-key -x -d "Store Gemini API key"
complete -c scansort -n "__fish_seen_subcommand_from config" -l gemini-model -x -a "gemini-3.1-flash-lite gemini-3.5-flash-lite" -d "Set Gemini model"
complete -c scansort -n "__fish_seen_subcommand_from config" -l autostart -x -a "enable disable" -d "Toggle auto-start on boot"
complete -c scansort -n "__fish_seen_subcommand_from config" -l context-menu -x -a "enable disable" -d "Toggle Windows Explorer context menu"
complete -c scansort -n "__fish_seen_subcommand_from config" -l ocr -x -a "enable disable" -d "Toggle OCR text layer embedding"
complete -c scansort -n "__fish_seen_subcommand_from config" -l ocr-menu -x -a "enable disable" -d "Toggle searchable context menu"
complete -c scansort -n "__fish_seen_subcommand_from config" -l rag-memory -x -a "enable disable" -d "Toggle self-improving filing memory"
complete -c scansort -n "__fish_seen_subcommand_from config" -l watch-folder -x -a "(__fish_complete_directories)" -d "Set watch folder"
complete -c scansort -n "__fish_seen_subcommand_from config" -l documents-folder -x -a "(__fish_complete_directories)" -d "Set documents root"
complete -c scansort -n "__fish_seen_subcommand_from config" -l fallback-folder -x -d "Set fallback folder"
complete -c scansort -n "__fish_seen_subcommand_from config" -l max-depth -x -d "Set max folder depth"
complete -c scansort -n "__fish_seen_subcommand_from config" -l mirror-csv -x -a "enable disable" -d "Mirror history CSV"
complete -c scansort -n "__fish_seen_subcommand_from config" -l auto-update -x -a "enable disable" -d "Toggle auto-update"
complete -c scansort -n "__fish_seen_subcommand_from config" -l update-check-interval -x -d "Set update check interval"
complete -c scansort -n "__fish_seen_subcommand_from config" -l dry-run -x -a "enable disable" -d "Toggle dry-run mode"

complete -c scansort -n "__fish_seen_subcommand_from review" -s g -l gui -d "Use GUI review dialog"
complete -c scansort -n "__fish_seen_subcommand_from review" -s c -l cli -d "Use interactive CLI review"
complete -c scansort -n "__fish_seen_subcommand_from review" -l limit -x -d "Limit number of items"

complete -c scansort -n "__fish_seen_subcommand_from logs" -s n -l lines -x -d "Lines to show"
complete -c scansort -n "__fish_seen_subcommand_from logs" -s f -l follow -d "Follow log output"
complete -c scansort -n "__fish_seen_subcommand_from logs" -l level -x -a "DEBUG INFO WARNING ERROR CRITICAL" -d "Filter log level"
complete -c scansort -n "__fish_seen_subcommand_from logs" -l clear -d "Clear log file"

complete -c scansort -n "__fish_seen_subcommand_from history" -s n -l limit -x -d "Limit records"
complete -c scansort -n "__fish_seen_subcommand_from history" -l status -x -a "SUCCESS DUPLICATE FAILED UNDONE COLLISION_RENAMED REVIEWED OCR_BACKFILLED DOCTOR_MERGED DISMISSED" -d "Filter by status"
complete -c scansort -n "__fish_seen_subcommand_from history" -s q -l search -x -d "Search query"
complete -c scansort -n "__fish_seen_subcommand_from history" -l reverse -d "Reverse order"
complete -c scansort -n "__fish_seen_subcommand_from history" -l json -d "Output JSON"

complete -c scansort -n "__fish_seen_subcommand_from stats" -l json -d "Output JSON"
complete -c scansort -n "__fish_seen_subcommand_from memory" -l list -d "List learned examples"
complete -c scansort -n "__fish_seen_subcommand_from memory" -l forget-folder -x -d "Forget a folder"
complete -c scansort -n "__fish_seen_subcommand_from memory" -l clear -d "Clear learned examples"
complete -c scansort -n "__fish_seen_subcommand_from memory" -l rebuild -d "Rebuild from history"
complete -c scansort -n "__fish_seen_subcommand_from memory" -s n -l limit -x -d "Limit examples"
complete -c scansort -n "__fish_seen_subcommand_from memory" -l json -d "Output JSON"
complete -c scansort -n "__fish_seen_subcommand_from rescan" -l json -d "Output JSON"
complete -c scansort -n "__fish_seen_subcommand_from rescan" -l doctor -d "Analyze folder health"
complete -c scansort -n "__fish_seen_subcommand_from check-update" -l json -d "Output JSON"
complete -c scansort -n "__fish_seen_subcommand_from completion" -a "bash zsh fish powershell" -d "Shell type"
"""

_POWERSHELL_TEMPLATE = """# PowerShell completion for scansort
Register-ArgumentCompleter -Native -CommandName scansort -ScriptBlock {
    param($wordToComplete, $commandAst, $cursorPosition)

    $subcommands = __SCAN_SORT_PS_SUBCOMMANDS__
    $elements = @($commandAst.CommandElements | ForEach-Object { "$_" })
    $words = @($elements -notlike '-*')

    if ($wordToComplete -notlike '-*' -and ($words.Count -le 1 -or ($words.Count -eq 2 -and $wordToComplete -ne ''))) {
        $subcommands | Where-Object { $_ -like "$wordToComplete*" } | ForEach-Object {
            [System.Management.Automation.CompletionResult]::new($_, $_, 'ParameterValue', $_)
        }
        return
    }

    $flags = @('--verbose', '-v', '--help')
    if (-not ($elements | Where-Object { $_ -in $subcommands })) {
        $flags += @('--version', '-V', '--dry-run', '--minimized')
    }
    if ($elements -contains 'watch') {
        $flags += @('--watch-folder', '--documents-root', '--dry-run', '--minimized')
    }
    elseif ($elements -contains 'file') {
        $flags += @('--copy', '-c', '--dry-run')
    }
    elseif ($elements -contains 'ocr-backfill') {
        $flags += @('--dry-run', '--limit', '--language')
    }
    elseif ($elements -contains 'config') {
        $flags += @('--show', '--json', '--path', '--get', '--set', '--set-key', '--watch-folder', '--documents-folder', '--gemini-model', '--fallback-folder', '--max-depth', '--mirror-csv', '--auto-update', '--update-check-interval', '--dry-run', '--autostart', '--context-menu', '--ocr', '--ocr-menu', '--rag-memory')
    }
    elseif ($elements -contains 'review') {
        $flags += @('--gui', '-g', '--cli', '-c', '--limit')
    }
    elseif ($elements -contains 'logs') {
        $flags += @('-n', '--lines', '-f', '--follow', '--level', '--clear')
    }
    elseif ($elements -contains 'history') {
        $flags += @('-n', '--limit', '--status', '-q', '--search', '--reverse', '--json')
    }
    elseif ($elements -contains 'rescan') {
        $flags += @('--json', '--doctor')
    }
    elseif ($elements -contains 'stats' -or $elements -contains 'check-update') {
        $flags += @('--json')
    }
    elseif ($elements -contains 'memory') {
        $flags += @('--list', '--forget-folder', '--clear', '--rebuild', '-n', '--limit', '--json')
    }

    $flags | Where-Object { $_ -like "$wordToComplete*" } | ForEach-Object {
        [System.Management.Automation.CompletionResult]::new($_, $_, 'ParameterName', $_)
    }
}
"""


def _render_template(template: str) -> str:
    """Substitute the canonical subcommand inventory into a shell template."""
    return template.replace("__SCAN_SORT_SUBCOMMANDS__", _SUBCOMMANDS_SPACE).replace(
        "__SCAN_SORT_PS_SUBCOMMANDS__", _SUBCOMMANDS_PS
    )


_SHELL_TEMPLATES = {
    "bash": _render_template(_BASH_TEMPLATE),
    "zsh": _render_template(_ZSH_TEMPLATE),
    "fish": _render_template(_FISH_TEMPLATE),
    "powershell": _render_template(_POWERSHELL_TEMPLATE),
}


def handle_completion(parsed: argparse.Namespace) -> int:
    """Generate shell completion script for the requested shell."""
    shell = CliArgs.from_namespace(parsed).shell.lower()
    template = _SHELL_TEMPLATES.get(shell)
    if not template:
        print(
            f"Unsupported shell: {shell}. Supported shells: bash, zsh, fish, powershell",
            file=sys.stderr,
        )
        return 1
    print(template.strip())
    return 0
