# Local tests

Run the public suite with python3 -B -m unittest discover -s tests. It checks input types and public wire formats without additional dependencies.

External benchmark cases separately test complete CLI outcomes with generated input. Keep the CLI and its file formats compatible so both tests and operator scripts continue to use normal entry points.
