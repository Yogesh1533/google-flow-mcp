# Tools (32)

| Group | Tools |
|---|---|
| Planning | project_create, project_list, project_get, project_save_script, project_save_shotlist, shot_update |
| Characters | character_create, character_add_reference, character_get, character_list |
| Flow | flow_status, flow_open_project, flow_generation_options, flow_quote, flow_submit, flow_collect, flow_calibrate |
| Extend | flow_extend_quote, flow_extend_submit, flow_extend_collect |
| Editing | video_extract_frame, video_stitch, reveal_in_file_manager |
| Self-repair | browser_snapshot, browser_screenshot, browser_click, browser_type, browser_press, browser_upload, browser_goto, selectors_get, selectors_update |

Modes: `text_to_video`, `frames_to_video`, `ingredients_to_video`, `create_image`, `image_to_image`.
Video qualities: original, 720p, 1080p, 4k (needs Ultra), gif. Image qualities: original, 1k, 2k, 4k.

Flow tools take the LOCAL project slug from `project_create`, not the Flow project title.
Only image/video files (png, jpg, webp, gif, mp4, mov, webm, m4v) can be uploaded, extracted or stitched.
`reveal_in_file_manager` only opens paths inside the FlowStudio folder.
Each saved media file gets a `.json` sidecar with the prompt and settings used.
