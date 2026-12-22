@echo off
rem ArduPilot Rover SITL (skid steer, stable) on Windows, without the Mission Planner GUI.
rem Uses the Cygwin build that Mission Planner's Simulation tab downloads (ArduRover.elf + cyg*.dll).
rem
rem   tools\sim\run_ardupilot_rover.bat [extra SITL arguments, e.g. --wipe]
rem
rem MAVLink on TCP 127.0.0.1 (all interfaces): SERIAL0 5760, SERIAL1 5762, SERIAL2 5763
rem (plus 10 x SITL_INSTANCE). Stop with Ctrl+C. See docs\robot_sim.md.
rem
rem Environment (optional):
rem   SITL_DIR       folder with ArduRover.elf (default %USERPROFILE%\Documents\Mission Planner\sitl)
rem   SITL_HOME      lat,lon,alt_m,heading_deg (default -35.363261,149.165230,584,353 = CMAC)
rem   SITL_INSTANCE  0..9 (default 0); several instances need different numbers
rem   SITL_CONTRACT  0 = stock ArduPilot parameters, without ardupilot_rover_contract.parm (S6.7: a robot
rem                  "as it is"); default 1
rem   SITL_EXTRA_PARM  one more .parm file, loaded last; e.g. tools\sim\ardupilot_rover_no_receiver.parm
rem                  (no RC receiver). Saved parameters win: add --wipe when it changes.
rem   SITL_EXTRA_PARM2 a second one, loaded after SITL_EXTRA_PARM (S8.6: tools\sim\robot1_aux.parm on top of
rem                  the robot1 replica)
setlocal
if not defined SITL_DIR set "SITL_DIR=%USERPROFILE%\Documents\Mission Planner\sitl"
if not defined SITL_HOME set "SITL_HOME=-35.363261,149.165230,584,353"
if not defined SITL_INSTANCE set "SITL_INSTANCE=0"
rem default parameter files of the same ArduPilot commit as the binary (git.txt)
set "PARAMS_URL=https://raw.githubusercontent.com/ArduPilot/ardupilot/7881f7523ec89641bd8b12da40573f7bf38ea9d1/Tools/autotest/default_params"

rem no parenthesised blocks around %SITL_DIR%: a ")" in the path would end them early
if exist "%SITL_DIR%\ArduRover.elf" goto have_elf
echo ERROR: "%SITL_DIR%\ArduRover.elf" not found.
echo Run Mission Planner - Simulation - Rover once, or see docs\robot_sim.md, or set SITL_DIR.
exit /b 1
:have_elf
call :fetch_param rover.parm || exit /b 1
call :fetch_param rover-skid.parm || exit /b 1

rem the robot contract on top of the ArduPilot defaults: link-loss failsafe, battery warnings
rem (see the file and docs\robot_params.md)
set "CONTRACT_PARM=%~dp0ardupilot_rover_contract.parm"
set "DEFAULTS=%SITL_DIR%\rover.parm,%SITL_DIR%\rover-skid.parm,%CONTRACT_PARM%"
if "%SITL_CONTRACT%"=="0" set "DEFAULTS=%SITL_DIR%\rover.parm,%SITL_DIR%\rover-skid.parm"
if not defined SITL_EXTRA_PARM goto defaults_done
rem absolute before pushd below: SITL resolves a relative path against .sim\...
for %%F in ("%SITL_EXTRA_PARM%") do set "SITL_EXTRA_PARM=%%~fF"
if exist "%SITL_EXTRA_PARM%" goto extra_found
echo ERROR: SITL_EXTRA_PARM "%SITL_EXTRA_PARM%" not found.
exit /b 1
:extra_found
set "DEFAULTS=%DEFAULTS%,%SITL_EXTRA_PARM%"
:defaults_done
if not defined SITL_EXTRA_PARM2 goto defaults2_done
for %%F in ("%SITL_EXTRA_PARM2%") do set "SITL_EXTRA_PARM2=%%~fF"
if exist "%SITL_EXTRA_PARM2%" goto extra2_found
echo ERROR: SITL_EXTRA_PARM2 "%SITL_EXTRA_PARM2%" not found.
exit /b 1
:extra2_found
set "DEFAULTS=%DEFAULTS%,%SITL_EXTRA_PARM2%"
:defaults2_done

rem eeprom.bin (saved parameters) and logs stay in .sim\ (git-ignored), one folder per instance
set "RUN_DIR=%~dp0..\..\.sim\ardupilot-rover-%SITL_INSTANCE%"
if not exist "%RUN_DIR%" mkdir "%RUN_DIR%"
pushd "%RUN_DIR%"
echo ArduPilot Rover SITL instance %SITL_INSTANCE% in %CD%
"%SITL_DIR%\ArduRover.elf" -Mrover-skid -s1 --home %SITL_HOME% --instance %SITL_INSTANCE% --serial0 tcp:0 --defaults "%DEFAULTS%" %*
set "RC=%ERRORLEVEL%"
popd
exit /b %RC%

:fetch_param
if exist "%SITL_DIR%\%~1" exit /b 0
echo Downloading %~1 ...
curl -sSf -o "%SITL_DIR%\%~1" "%PARAMS_URL%/%~1"
if not errorlevel 1 exit /b 0
echo ERROR: could not download %~1
exit /b 1
