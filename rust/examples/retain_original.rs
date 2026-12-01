use answer_autopilot::originals::retain_original;
use std::path::Path;

fn main() -> std::io::Result<()> {
    let args: Vec<_> = std::env::args_os().skip(1).collect();
    if let [home, paths @ ..] = args.as_slice() {
        for path in paths {
            println!(
                "{}",
                retain_original(Path::new(path), Path::new(home))?.display()
            );
        }
        return Ok(());
    }
    Err(std::io::Error::new(
        std::io::ErrorKind::InvalidInput,
        "usage: retain_original HOME IMAGE...",
    ))
}
