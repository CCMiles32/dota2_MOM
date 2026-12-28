@echo off
rem Starts the Midway of Madness shop suggestion overlay.
cd /d "%~dp0"
if not exist data\base.json (
  echo First run: installing what the overlay needs and downloading data...
  python -m pip install -q -r requirements.txt
  python setup_data.py
)
python -c "import lightgbm" 2>nul || (
  echo Installing the model package...
  python -m pip install -q -r requirements.txt
)
start "" pythonw app.py
