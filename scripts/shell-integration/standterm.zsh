# Report command start, end and exit code to StandTerm (OSC 133).
# Load it from ~/.zshrc on any host: . /path/to/standterm.zsh
if [[ -o interactive && -z ${__standterm_loaded-} ]]; then
    __standterm_loaded=1
    __standterm_precmd() {
        local exit_status=$?
        print -n "\e]133;D;${exit_status}\e\\\\\e]133;A\e\\\\"
        return $exit_status
    }
    __standterm_preexec() {
        print -n "\e]133;C\e\\\\"
    }
    precmd_functions=(__standterm_precmd ${precmd_functions-})
    preexec_functions+=(__standterm_preexec)
fi
