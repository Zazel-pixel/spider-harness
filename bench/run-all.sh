#!/usr/bin/env bash
set -u
cd "$(dirname "$0")/.."
C="python3 bench/campaign.py --total-cap 45"
# Every series. Needs ANTHROPIC_API_KEY. Hard cap: --total-cap USD across series, 0.60 USD per cell.
$C --series cocoon-auto --cloud-models anthropic/claude-haiku-5-5 --arms adaptive --plant --cocoon auto
$C --series cocoon-off --cloud-models anthropic/claude-haiku-5-5 --arms adaptive --plant --cocoon off
$C --series cloud-ladder --cloud-models anthropic/claude-haiku-5-5,anthropic/claude-sonnet-5-5,anthropic/claude-opus-5-5 --arms frugal,adaptive,thorough,cloud-alone --runs 3
$C --series hard-tasks --cloud-models anthropic/claude-haiku-5-5,anthropic/claude-sonnet-5-5,anthropic/claude-opus-5-5 --arms frugal,adaptive,thorough,cloud-alone --runs 3 --tasks hard1_cache_key,hard2_tie_order,hard3_exact_split,hard4_half_open
$C --series frugal-curve --cloud-models anthropic/claude-haiku-5-5 --arms frugal-1,frugal-2,frugal-3,frugal-5 --runs 3 --tasks task9_boundary_one_file,task10_cause_in_helper,task11_two_files_two_bugs,task12_wrong_default,task13_wrong_operator,task14_mutated_argument,task15_cause_two_imports_away,task16_ignored_constructor_parameter,task17_wrong_separator,task18_loop_off_by_one,hard1_cache_key,hard2_tie_order,hard3_exact_split,hard4_half_open
$C --series mutant --mutant-protocol --cloud-models anthropic/claude-haiku-5-5 --runs 2 --tasks task9_boundary_one_file,task10_cause_in_helper,task11_two_files_two_bugs,task12_wrong_default,task13_wrong_operator,task14_mutated_argument,task15_cause_two_imports_away,task16_ignored_constructor_parameter,task17_wrong_separator,task18_loop_off_by_one,hard1_cache_key,hard2_tie_order,hard3_exact_split,hard4_half_open
python3 bench/report.py && python3 docs/make_charts.py
