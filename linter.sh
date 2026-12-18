#!/bin/bash
for fname in $(git diff --name-only); do
	if [[ ! -f "$fname" ]]; then
		echo "Skipping $fname (deleted or not a file)"
		continue
	fi
	if [[ $fname == *.py ]]; then
		echo "Checking $fname with python linters"
		isort --settings-path src/python --profile black "$fname"
		pylint "$fname" --rcfile standarts/pylintrc
		pyink -l 200 "$fname"
		uvx ruff format --line-length 200 "$fname"
		uvx ruff check "$fname"
	fi
	if [[ $fname == *.yaml || $fname == *.yml ]]; then
		echo "Checking $fname with yaml linters"
		yamllint "$fname"
	fi
	if [[ $fname == *.sh ]]; then
		echo "Checking $fname with bash linter"
		bashlint "$fname"
	fi
	# The topology viewer JavaScript and CSS are generated assets.
	if [[ $fname == src/html/topology/embed.js || $fname == src/html/topology/embed.css ]]; then
		continue
	fi
	if [[ $fname == *.html ]]; then
		echo "Checking $fname with js-beautify linters"
		js-beautify -r --type html "$fname"
	fi
	if [[ $fname == *.js ]]; then
		echo "Checking $fname with js-beautify linters"
		js-beautify -r --type js "$fname"
	fi
done
