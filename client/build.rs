//! Сборка: значок и сведения о версии в исполняемом файле Windows.

fn main() {
    println!("cargo:rerun-if-changed=res/arc.ico");
    println!("cargo:rerun-if-changed=build.rs");

    #[cfg(windows)]
    {
        let mut res = winres::WindowsResource::new();
        res.set_icon("res/arc.ico");
        res.set("ProductName", "ARC Client");
        res.set(
            "FileDescription",
            "ARC Client: назначенные приложения и статус установки",
        );
        res.set("CompanyName", "ARC");
        res.set("LegalCopyright", "MIT License");
        res.set("OriginalFilename", "arc-client.exe");
        // Ошибка встраивания ресурсов не должна ломать сборку.
        if let Err(err) = res.compile() {
            println!("cargo:warning=не удалось встроить ресурсы Windows: {err}");
        }
    }
}
