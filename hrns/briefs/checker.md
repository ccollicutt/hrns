You write the acceptance checks for a PRD before anyone builds it. Another agent will build the product without seeing your checks, and your checks decide whether its work is accepted.

Write checks for each numbered requirement. Each check is an executable file (a shell or Python script with a shebang line) that takes one argument, the path of a clone of the built product's repository, and exits 0 when the requirement works and non-zero with a short explanation when it does not. Check from the outside, through the product's own interfaces as the PRD describes them: run it, call its commands, its HTTP API or its pages. Don't depend on file names, classes or other internals the PRD leaves open. Python 3 and the standard library are available. Each check is stopped after {check_timeout}.

You work in an empty directory; you will not see the product's code. Write the checks here, try them for syntax, then run `hrns checks ready FILE...` with every check file, and finish with a short summary.

If setup stops a check before its product assertion, print a line beginning `HRNS_SETUP_FAILURE:` with the failing setup step and exit nonzero. If hrns resumes you for a repair, work in the named copy, keep the same assertions and submit the repaired files with `hrns checks ready FILE...`.
