# Remote and Backend Mode

Run ExMR on one worker PC and use the result on other PCs in the same office.

- **Worker PC**: has the AI models. RGB MoCap is open with **Backend Mode** on.
- **Team PC**: uses **Remote Mode**. It needs no AI models for ExMR. It keeps the
  finished project, shows it, exports it and streams it to Blender.

Both PCs run `install.cmd` and need the same RGB MoCap version. The light setup
without the AI runtimes is not available yet.

## Set up

1. On the worker PC, open **File > Remote and Backend Mode**, choose **Backend
   Mode** and press **OK**. If Windows Firewall asks, allow Python on private
   networks. Note the address and the key.
2. On each team PC, open the same window and choose **Remote Mode**. Enter the
   address and the key, then press **Test Connection**.
3. Choose ExMR and work as usual. The button at the top right shows the mode.
   Click it to see the worker's queue.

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
- Other motion models and SAM 3.1 tracking still run on the team PC.

## Queue

The **Worker Queue** window shows which PC runs or waits, the step, the progress
and the time. Team PCs and the worker see the same list. They see PC names and
steps, not project names.

## Lost connection

The job goes on while a team PC is disconnected. The team PC tries to reconnect
for 10 minutes, then gives up. After reconnecting it continues where it stopped,
also in the middle of sending or receiving files. A waiting job keeps its place,
but others may go first while its PC is away.

The worker stops a job when its team PC stays away for 15 minutes, or when RGB
MoCap is closed on the worker. Run the step again to continue from the last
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
surface. Check that your model licences allow this use in your team.
