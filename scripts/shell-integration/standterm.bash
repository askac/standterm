# Report command start, end and exit code to StandTerm (OSC 133).
# Load it from ~/.bashrc on any host: . /path/to/standterm.bash
# Requires an interactive bash 4.4 or newer; other shells are left unchanged.
if [[ $- == *i* && -z ${__standterm_loaded-} ]] && ((BASH_VERSINFO[0] * 100 + BASH_VERSINFO[1] >= 404)); then
    __standterm_loaded=1
    __standterm_prompt() {
        local status=$?
        printf '\e]133;D;%s\e\\\e]133;A\e\\' "$status"
        return "$status"
    }
    PROMPT_COMMAND="__standterm_prompt${PROMPT_COMMAND:+$'\n'$PROMPT_COMMAND}"
    PS0="${PS0-}"'\e]133;C\e\\'
fi
