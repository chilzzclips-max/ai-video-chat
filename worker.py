import os
import tempfile
import subprocess

from google import genai
import boto3
from supabase import create_client, Client
from PIL import Image, ImageDraw


SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
CF_ACCOUNT_ID = os.environ.get("CF_ACCOUNT_ID")
CF_ACCESS_KEY_ID = os.environ.get("CF_ACCESS_KEY_ID")
CF_SECRET_ACCESS_KEY = os.environ.get("CF_SECRET_ACCESS_KEY")
CF_BUCKET_NAME = os.environ.get("CF_BUCKET_NAME")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")

required = {
    "SUPABASE_URL": SUPABASE_URL,
    "SUPABASE_SERVICE_ROLE_KEY": SUPABASE_SERVICE_ROLE_KEY,
    "CF_ACCOUNT_ID": CF_ACCOUNT_ID,
    "CF_ACCESS_KEY_ID": CF_ACCESS_KEY_ID,
    "CF_SECRET_ACCESS_KEY": CF_SECRET_ACCESS_KEY,
    "CF_BUCKET_NAME": CF_BUCKET_NAME,
    "GEMINI_API_KEY": GEMINI_API_KEY,
}
missing = [name for name, value in required.items() if not value]
if missing:
    raise RuntimeError("Missing required secrets: " + ", ".join(missing))

supabase: Client = create_client(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY)
ai_client = genai.Client(api_key=GEMINI_API_KEY)

s3 = boto3.client(
    "s3",
    endpoint_url=f"https://{CF_ACCOUNT_ID}.r2.cloudflarestorage.com",
    aws_access_key_id=CF_ACCESS_KEY_ID,
    aws_secret_access_key=CF_SECRET_ACCESS_KEY,
    region_name="auto",
)


def fetch_pending_job():
    response = (
        supabase.table("video_jobs")
        .select("*")
        .eq("status", "pending")
        .order("created_at", desc=False)
        .limit(1)
        .execute()
    )
    return response.data[0] if response.data else None


def update_job_status(job_id, status, video_url=None, error_msg=None):
    update_data = {"status": status}
    if video_url:
        update_data["video_url"] = video_url
    if error_msg:
        update_data["error"] = error_msg
    supabase.table("video_jobs").update(update_data).eq("id", job_id).execute()


def generate_video_content(prompt):
    response = ai_client.models.generate_content(
        model="gemini-2.5-flash",
        contents=(
            "Create a short 3-line engaging text script for an AI video based on "
            f"this prompt: {prompt}. Return only the lines separated by newlines."
        ),
    )
    return [line.strip() for line in response.text.strip().split("\n") if line.strip()]


def render_mp4_frames(lines, output_path):
    with tempfile.TemporaryDirectory() as tmpdir:
        frame_files = []
        for line_index, line in enumerate(lines):
            img = Image.new("RGB", (720, 1280), color=(15, 23, 42))
            draw = ImageDraw.Draw(img)

            # Use a basic centered multi-line layout that does not require a font file.
            line = line[:100]
            words = line.split()
            lines_for_frame = []
            current = ""
            for word in words:
                candidate = f"{current} {word}".strip()
                if len(candidate) <= 28:
                    current = candidate
                else:
                    lines_for_frame.append(current)
                    current = word
            if current:
                lines_for_frame.append(current)

            y = 560
            for frame_line in lines_for_frame:
                draw.text((50, y), frame_line, fill=(255, 255, 255))
                y += 45

            for frame_index in range(30):
                frame_name = os.path.join(tmpdir, f"frame_{line_index}_{frame_index:03d}.png")
                img.save(frame_name)
                frame_files.append(frame_name)

        list_file_path = os.path.join(tmpdir, "frames.txt")
        with open(list_file_path, "w", encoding="utf-8") as frame_list:
            for frame in frame_files:
                frame_list.write(f"file '{frame}'\nduration 0.033\n")

        subprocess.run(
            [
                "ffmpeg", "-y", "-f", "concat", "-safe", "0",
                "-i", list_file_path, "-c:v", "libx264",
                "-pix_fmt", "yuv420p", output_path,
            ],
            check=True,
        )


def process_job(job):
    job_id = job["id"]
    prompt = job["prompt"]
    print(f"Processing Job ID {job_id}")

    try:
        update_job_status(job_id, "processing")
        lines = generate_video_content(prompt)
        if not lines:
            raise RuntimeError("Gemini returned an empty script")

        output_mp4 = f"/tmp/{job_id}.mp4"
        render_mp4_frames(lines, output_mp4)

        file_key = f"videos/{job_id}.mp4"
        with open(output_mp4, "rb") as video_file:
            s3.upload_fileobj(
                video_file,
                CF_BUCKET_NAME,
                file_key,
                ExtraArgs={"ContentType": "video/mp4"},
            )

        video_url = f"https://pub-{CF_ACCOUNT_ID}.r2.dev/{file_key}"
        update_job_status(job_id, "completed", video_url=video_url)
        print(f"Job {job_id} completed: {video_url}")

    except Exception as exc:
        error_message = str(exc)
        print(f"Error processing job {job_id}: {error_message}")
        update_job_status(job_id, "failed", error_msg=error_message)


def main():
    processed = 0
    while True:
        job = fetch_pending_job()
        if not job:
            break
        process_job(job)
        processed += 1

    print(f"Processed {processed} pending job(s).")


if __name__ == "__main__":
    main()
