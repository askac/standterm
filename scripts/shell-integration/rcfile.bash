# Used by StandTerm for Local Shell. Bash reads this file in place of ~/.bashrc.
if [ -f ~/.bashrc ]; then
    . ~/.bashrc
fi
. "${BASH_SOURCE[0]%/*}/standterm.bash"
