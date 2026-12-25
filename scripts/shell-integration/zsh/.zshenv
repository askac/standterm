# Used by StandTerm for Local Shell. Restore the user's ZDOTDIR first, so zsh
# reads every later startup file from its normal place.
if [[ -n ${STANDTERM_USER_ZDOTDIR-} ]]; then
    ZDOTDIR=$STANDTERM_USER_ZDOTDIR
    unset STANDTERM_USER_ZDOTDIR
else
    unset ZDOTDIR
fi
__standterm_script=${${(%):-%x}:A:h:h}/standterm.zsh
if [[ -f ${ZDOTDIR:-$HOME}/.zshenv ]]; then
    . "${ZDOTDIR:-$HOME}/.zshenv"
fi
. "$__standterm_script"
unset __standterm_script
