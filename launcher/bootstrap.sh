#!/usr/bin/env bash
set -u
action=$1
shift
if (( EUID == 0 )); then
    printf '%s\n' 'Запустите EXPIM от обычного пользователя, без sudo.' >&2
    exit 1
fi
if ! mkdir -p logs; then
    printf '%s\n' 'Не удаётся создать logs. Распакуйте архив в папку, доступную для записи.' >&2
    exit 1
fi
log=$(mktemp logs/bootstrap-linux-XXXXXX.log) || {
    printf '%s\n' 'Не удаётся создать журнал запуска в logs.' >&2
    exit 1
}
ID=unknown ID_LIKE= PRETTY_NAME=Linux
if [[ -r /etc/os-release ]]; then
    . /etc/os-release
fi
printf 'Проверка окружения… %s\n' "${PRETTY_NAME:-Linux}"
printf 'Distribution: %s (%s)\n' "$ID" "$ID_LIKE" >>"$log"

manual_help() {
    printf '%s\n' 'Нужен Python 3.11–3.14 с модулями venv и ensurepip.' \
        'Установите подходящую версию из репозитория дистрибутива или через официальные пакеты Python.' \
        'Если в репозитории только более старая версия, воспользуйтесь поддерживаемым выпуском Linux или Docker.' \
        "Журнал: $log" >&2
}

find_python() {
    python= candidate=
    # Prefer a usable project environment, then a supported system interpreter.
    for candidate in .venv-linux/bin/python python3 python3.14 python3.13 python3.12 python3.11; do
        if command -v "$candidate" >/dev/null 2>&1 &&
           "$candidate" -c 'import sys; sys.exit(not ((3,11) <= sys.version_info[:2] < (3,15)))' >>"$log" 2>&1; then
            python=$candidate
            return 0
        fi
    done
    return 1
}

ask_install() {
    local manager= answer=
    local -a packages=() command_line=()
    case " $ID $ID_LIKE " in
        *" ubuntu "*|*" debian "*|*" linuxmint "*)
            if command -v apt-get >/dev/null; then manager=apt-get; fi ;;
        *" fedora "*)
            if command -v dnf >/dev/null; then manager=dnf; fi ;;
    esac
    if [[ -z "$manager" ]]; then
        printf '%s\n' 'Поддерживаемый пакетный менеджер apt или dnf не найден.' >&2
        return 1
    fi
    if [[ "$manager" == apt-get ]]; then
        if [[ -n "$python" ]]; then
            local minor
            minor=$("$python" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")') || return 1
            packages=("python${minor}-venv")
        else
            packages=(python3 python3-venv)
        fi
    else
        packages=(python3 python3-pip)
    fi
    printf 'Установить системные пакеты через %s: %s? [y/N]: ' "$manager" "${packages[*]}"
    read -r answer || return 1
    case "$answer" in
        y|Y|yes|YES|д|Д|да|Да|ДА) ;;
        *) printf '%s\n' 'Установка не подтверждена.'; return 1 ;;
    esac
    if ! command -v sudo >/dev/null; then
        printf '%s\n' 'sudo недоступен. Попросите администратора установить указанные пакеты.' >&2
        return 1
    fi
    command_line=(sudo "$manager" install "${packages[@]}")
    printf 'Installer: %s\n' "${command_line[*]}" >>"$log"
    # Keep the package manager's real status despite tee.
    "${command_line[@]}" 2>&1 | tee -a "$log"
    local status=${PIPESTATUS[0]}
    if (( status != 0 )); then
        printf '%s\n' "Установка не завершилась. Проверьте сеть, права sudo и журнал $log." >&2
        return 1
    fi
    hash -r
}

have_venv() {
    if [[ "$python" == .venv-linux/bin/python ]]; then return 0; fi
    [[ -n "$python" ]] && "$python" -c 'import venv, ensurepip' >>"$log" 2>&1
}

if ! find_python; then
    if [[ "$action" == stop && ! -f .launch-linux/instance.json ]]; then
        printf '%s\n' 'У этой папки нет запущенного экземпляра EXPIM.'
        exit 0
    fi
fi
if [[ "$action" == start ]] && ! have_venv; then
    printf '%s\n' 'Не найден подходящий Python или недоступен модуль venv/ensurepip.'
    if ! ask_install || ! find_python || ! have_venv; then
        manual_help
        exit 1
    fi
elif [[ -z "$python" ]]; then
    manual_help
    exit 1
fi

exec "$python" -m launcher.main "$action" "$@"
