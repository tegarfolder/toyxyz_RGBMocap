# Remote and Backend Mode

Run ExMR on one worker PC and use the result on other PCs in the same office.

- **Worker PC**: has the AI models. **Backend Mode** is on and runs in the tray.
- **Team PC**: uses **Remote Mode**. It needs no AI models for ExMR. It keeps the
  finished project, shows it, exports it and streams it to Blender.

Both PCs need the same RGB MoCap version, from the same Git repository and branch.

## Install

| PC | Run | Download | Disk space |
| --- | --- | --- | --- |
| Worker PC | `install.cmd`, then Model Manager | about 8 GB, plus the models | about 35 GB free for setup, plus the models |
| Team PC | `install_team.cmd` | about 1 GB | 6 GB free for setup, about 3.5 GB used |

To set up a new team PC, download
[`Get_RGBMoCap.bat`](https://github.com/tegarfolder/toyxyz_RGBMocap/raw/main/Get_RGBMoCap.bat)
and run it. It checks for Git and offers to install it, then downloads RGB MoCap
into `C:\RGBMoCap`. Then run `install_team.cmd` in that folder.

The team setup has the app, Blender and FFmpeg. It leaves out PyTorch and the
other AI packages, so the PC needs no NVIDIA GPU for ExMR. The
3D preview needs OpenGL 4.3. Use a short folder such as `C:\RGBMoCap`.
When it finishes, start RGB MoCap from the Start menu. If you move the folder, run
`install_team.cmd` again to update the Start menu entry. If you delete the folder,
also remove **RGB MoCap** from the Start menu.

A PC that already has the full installation does not need the team setup. Turn on
Remote Mode there.

`update.cmd` and `install.cmd` keep the team setup. To run AI models on a team PC
later, run `install.cmd --full`. It downloads the full installation.

## Set up

1. On the worker PC, open **File > Remote and Backend Mode**, choose **Backend
   Mode** and press **OK**. The small Backend Mode window replaces the app. If Windows
   Firewall asks, allow Python on private networks. Then press
   **Export...**, save the file and copy the password.
2. Start RGB MoCap on each team PC. With the team setup, the window for the worker
   PC opens by itself. With the full installation, open **File > Remote and Backend
   Mode** and choose **Remote Mode**. Press **Import...**, choose the file and enter
   the password. RGB MoCap fills in the address, port and key and tests the
   connection. You can also enter them by hand. Press **OK**.
3. Choose ExMR and work as usual. The button at the top right shows the mode.
   Click it to see the worker's queue.

### The settings file

The `.rgbremote` file is encrypted with AES-256. Its password is random and is not
stored in the file, so send the two separately, for example the file by email and the
password by chat. Whoever has both can run processing on the worker PC.

A team PC can also press **Export...** to pass its worker PC on. If the worker PC's
address or key changes, export a new file and import it on each team PC. **New Key**
on the worker PC makes all older files useless.

## Backend Mode on the worker PC

In Backend Mode, RGB MoCap opens only a small window with the backend settings and
the worker queue. It has no 3D view, so it also works on a PC without a monitor.

- **Close** the window to keep Backend Mode running in the tray. Click the tray icon,
  or start RGB MoCap again, to open it. Choose **Quit** to stop it.
- **Start when I sign in to Windows** starts it in the tray at login. RGB MoCap asks
  about this the first time. It adds the task `RGB MoCap Backend` to the Windows Task
  Scheduler. Windows may ask for administrator permission once, not for later changes.
- **Open Full App** opens the motion workspace, for example for Model Manager. Team
  jobs keep running, also when you close it again.
- **Turn Off Backend Mode** returns to the full app.

Quit Backend Mode before you run `update.cmd`, `install.cmd` or another setup.
Messages are saved in `cache\remote\backend.log`. If you move or delete the RGB MoCap
folder, remove the old task in Task Scheduler.

The PC must be signed in to Windows. Backend Mode does not start at the sign-in screen.

## What the team setup can do

| Works on the team PC | Needs the full installation |
| --- | --- |
| ExMR, Find person and Motion Correction, on the worker PC | Other motion models |
| Preview, projects, webcam recording | Full-body check while recording |
| FBX, BVH and Blend export | RIFE Frame Interpolation |
| Character import and retargeting | Track Face, SAM 3.1 and object tracking |
| Streaming to Blender | Reconstruction with `RGBMoCapCLI.cmd` (its exports work) |

## Change the worker PC

Set up Backend Mode on the new PC, then enter its address on the team PCs. Saved
workers stay in the list, so you can switch between them. If you enter the old
key on the new worker PC, team PCs only need the new address. If the new PC also
takes over the old address, they need no change.

Projects stay complete on the team PC and do not belong to one worker. A new
worker with the same model files reuses finished ExMR steps.

## What happens

- Preparing the video, the preview, FBX/BVH export and streaming run on the team
  PC. Finding people, tracking, ExMR, Motion Correction and Prepare Preview run
  on the worker.
- Only changed project files are sent. The original video is not sent, only the
  prepared clip.
- The worker runs one job at a time. Its own jobs wait in the same queue.
- **Cancel** stops the job on the worker and frees its place in the queue.
- Other motion models and SAM 3.1 tracking do not use the worker. They run on a PC
  with the full installation.

## Queue

The **Worker Queue** window shows which PC runs or waits, the step, the progress
and the time. Team PCs and the worker see the same list. They see PC names and
steps, not project names.

## Lost connection

The job goes on while a team PC is disconnected. The team PC tries to reconnect
for 10 minutes, then gives up. After reconnecting it continues where it stopped,
also in the middle of sending or receiving files. A waiting job keeps its place,
but others may go first while its PC is away.

The worker stops a job when its team PC stays away for 15 minutes, or when you quit
Backend Mode on the worker. Run the step again to continue from the last
finished part.

## Storage on the worker

The worker keeps temporary project copies in `cache\remote\projects`, so only
changes need to be sent. It removes a copy after 7 days without use. Change this
with **Keep copies for** in the Backend Mode settings. When less than 10 GB is
free on the drive, the oldest copies go earlier. Copies in use are never removed.

**Clear Copies** in the Worker Queue window on the worker removes them now, except
those used in the last 10 minutes. Projects on the team PCs are not affected.

## Security

Use it on a trusted local network only. PCs outside the local network are
refused, and every request must be signed with the key. The key itself is not
sent. Project files are not encrypted on the way. Anyone with the key can run
processing on the worker PC, and project files can contain code that runs when
they are loaded. Share the key only with your team. **New Key** locks out
everyone who has the old one.

The team PC receives one file derived from the SMPL-X body model, for the 3D
surface and character retargeting. Check that your model licences allow this use in your team.
