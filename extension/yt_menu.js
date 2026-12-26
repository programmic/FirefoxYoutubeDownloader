console.log(
    "===================================="
);

console.log(
    "[YT SMART DOWNLOADER] SCRIPT LOADED"
);


console.log(
    "===================================="
);


/* DEBUG START


document.addEventListener("click", (event) => {

    const target = event.target;

    console.log("========== YOUTUBE CLICK ==========");
    console.log("Target:", target);
    console.log("Tag:", target.tagName);

    let element = target;

    for (let i = 0; element && i < 15; i++) {

        console.log(`ANCESTOR ${i}:`, {
            tag: element.tagName,
            id: element.id,
            className: element.className,
            attributes: [...element.attributes].reduce(
                (obj, attr) => {
                    obj[attr.name] = attr.value;
                    return obj;
                },
                {}
            )
        });

        element = element.parentElement;
    }

    console.log("===================================");

}, true);

// DEBUG END */


(() => {
    "use strict";

    const ITEM_ID = "yt-smart-downloader-item";
    const LABEL = "Smart Download";



    let activeVideoUrl = null;

    document.addEventListener("click", (event) => {

        // Ignore our own download menu.
        if (event.target.closest("#yt-smart-downloader-item")) {
            return;
        }

        const lockupMenuButton = event.target.closest(
            ".ytLockupMetadataViewModelMenuButton"
        );
        const searchMenuButton = event.target.closest(
            "ytd-video-renderer ytd-menu-renderer, ytd-video-renderer #menu"
        );

        if (!lockupMenuButton && !searchMenuButton) return;

        let videoId;
        if (lockupMenuButton) {
            const lockup = lockupMenuButton.closest(
                ".ytLockupViewModelHost"
            );

            const match = lockup?.className.match(
                /(?:^|\s)content-id-([a-zA-Z0-9_-]{11})(?:\s|$)/
            );
            videoId = match?.[1];
        } else {
            const renderer = searchMenuButton.closest("ytd-video-renderer");
            const videoLink = renderer?.querySelector(
                "a#video-title[href], a#video-title-link[href], a[href*='/watch?v=']"
            );

            if (videoLink) {
                videoId = new URL(videoLink.href, location.href)
                    .searchParams.get("v");
            }
        }

        if (!videoId || !/^[a-zA-Z0-9_-]{11}$/.test(videoId)) {
            console.warn(
                "[YT Smart Downloader] Video ID not found"
            );
            return;
        }

        activeVideoUrl =
            `https://www.youtube.com/watch?v=${videoId}`;

        console.log(
            "[YT Smart Downloader] Captured video:",
            activeVideoUrl
        );

    }, true);



    // ==========================================
    // CREATE DOWNLOAD MENU ITEM
    // ==========================================

    function attachDownloadHandler(item, button, title, setBusy) {
        button.addEventListener("click", async () => {

            if (!activeVideoUrl) {
                title.textContent = "Could not identify video";
                return;
            }

            setBusy(true);
            title.textContent = "Queuing download...";

            try {

                const result = await browser.runtime.sendMessage({
                    action: "downloadUrl",
                    url: activeVideoUrl
                });

                title.textContent =
                    result?.message || "Download request sent";

                console.log(
                    "[YT Smart Downloader]",
                    result
                );

            } catch (error) {

                console.error(
                    "[YT Smart Downloader]",
                    error
                );

                title.textContent = "Download failed";
            }

            setTimeout(() => {

                if (!item.isConnected) return;

                setBusy(false);
                title.textContent = LABEL;

            }, 2500);

        });
    }

    function createMenuItem() {

        const item = document.createElement(
            "yt-list-item-view-model"
        );

        item.id = ITEM_ID;
        item.className = "ytListItemViewModelHost";

        item.setAttribute(
            "role",
            "presentation"
        );

        const button = document.createElement("button");

        button.type = "button";

        button.setAttribute(
            "role",
            "menuitem"
        );

        button.className = [
            "ytButtonOrAnchorHost",
            "ytButtonOrAnchorButton",
            "ytListItemViewModelButtonOrAnchor"
        ].join(" ");

        button.style.cssText = `
            width: 100%;
            height: 40px;
            box-sizing: border-box;
            padding: 0 10px 0 4px;
            color: inherit;
            background: transparent;
            border: none;
            text-align: left;
            cursor: pointer;
            display: flex;
            flex-direction: row;
            align-items: center;
            font-size: 14px;
            line-height: 20px;
        `;

        const icon = document.createElement("span");
        const iconUrl = browser.runtime.getURL(
            "icons/iconizer-io_download_icon.svg"
        );

        icon.setAttribute("aria-hidden", "true");
        icon.style.cssText = `
            display: block;
            width: 24px;
            height: 24px;
            flex: 0 0 24px;
            margin-left: 12px;
            background-color: currentColor;
            transition: background-color 180ms ease;
            mask: url("${iconUrl}") center / contain no-repeat;
        `;

        const title = document.createElement("span");

        title.className = "ytListItemViewModelTitle";
        title.textContent = LABEL;
        title.style.cssText = `
            font-size: 14px;
            line-height: 20px;
        `;

        const textWrapper = document.createElement("span");

        textWrapper.className = "ytListItemViewModelTextWrapper";
        textWrapper.style.cssText = `
            display: flex;
            align-items: center;
            min-width: 0;
            margin-left: -58px;
        `;
        textWrapper.appendChild(title);

        button.appendChild(icon);
        button.appendChild(textWrapper);
        item.appendChild(button);

        button.addEventListener("mouseenter", () => {
            icon.style.backgroundColor = "#0165fd";
        });

        button.addEventListener("mouseleave", () => {
            icon.style.backgroundColor = "currentColor";
        });

        attachDownloadHandler(
            item,
            button,
            title,
            (busy) => { button.disabled = busy; }
        );

        return item;
    }

    function createSearchMenuItem() {
        const item = document.createElement("tp-yt-paper-item");
        item.id = ITEM_ID;
        item.className = "style-scope ytd-menu-service-item-renderer";
        item.setAttribute("role", "menuitem");
        item.setAttribute("style-target", "host");
        item.setAttribute("tabindex", "0");
        item.setAttribute("aria-disabled", "false");
        item.style.cssText = `
            display: flex;
            align-items: center;
            box-sizing: border-box;
            min-height: 48px;
            padding: 0 16px;
            color: inherit;
            font: inherit;
            cursor: pointer;
        `;

        const icon = document.createElement("span");
        icon.setAttribute("aria-hidden", "true");
        icon.style.cssText = `
            display: block;
            width: 24px;
            height: 24px;
            flex: 0 0 24px;
            margin-right: 16px;
        `;
        const iconMask = document.createElement("span");
        const iconUrl = browser.runtime.getURL(
            "icons/iconizer-io_download_icon.svg"
        );
        iconMask.style.cssText = `
            display: block;
            width: 100%;
            height: 100%;
            background-color: currentColor;
            transition: background-color 180ms ease;
            mask: url("${iconUrl}") center / contain no-repeat;
        `;
        icon.appendChild(iconMask);

        const title = document.createElement("span");
        title.textContent = LABEL;
        title.style.cssText = `
            display: block;
            font-size: 14px;
            line-height: 20px;
        `;
        item.append(icon, title);

        item.addEventListener("mouseenter", () => {
            iconMask.style.backgroundColor = "#0165fd";
        });

        item.addEventListener("mouseleave", () => {
            iconMask.style.backgroundColor = "currentColor";
        });

        attachDownloadHandler(
            item,
            item,
            title,
            (busy) => {
                item.setAttribute("aria-disabled", String(busy));
                item.style.pointerEvents = busy ? "none" : "";
            }
        );

        return item;
    }


    // ==========================================
    // PROCESS YOUTUBE MENUS
    // ==========================================

    function processMenus() {

        const menus = document.querySelectorAll(
            "yt-list-view-model"
        );

        for (const menu of menus) {

            const nativeDownload = menu.querySelector(
                ":scope > yt-download-list-item-view-model"
            );

            if (!nativeDownload) continue;

            if (menu.querySelector(`#${ITEM_ID}`)) continue;

            const item = createMenuItem();

            nativeDownload.after(item);

            console.log(
                "[YT Smart Downloader] Successfully injected!"
            );
        }

        const searchMenus = document.querySelectorAll(
            "ytd-menu-popup-renderer"
        );

        for (const menu of searchMenus) {
            const listbox = menu.querySelector(
                "tp-yt-paper-listbox#items"
            );
            if (!listbox || listbox.querySelector(`#${ITEM_ID}`)) continue;

            const queueItem = [...listbox.children].find((child) =>
                child.matches("ytd-menu-service-item-renderer")
                && child.querySelector(".text-wrapper .title")
                    ?.textContent.trim() === "Add to queue"
            );
            if (!queueItem) continue;

            queueItem.after(createSearchMenuItem());

            console.log(
                "[YT Smart Downloader] Injected into search menu"
            );
        }
    }


    // ==========================================
    // MUTATION OBSERVER
    // ==========================================

    let scheduled = false;

    function scheduleProcessing() {

        if (scheduled) return;

        scheduled = true;

        requestAnimationFrame(() => {

            scheduled = false;

            processMenus();

        });
    }

    const observer = new MutationObserver(
        scheduleProcessing
    );

    observer.observe(document.documentElement, {

        childList: true,
        subtree: true,
        attributes: true,

        attributeFilter: [
            "style",
            "class",
            "hidden"
        ]

    });


    // ==========================================
    // INITIALIZE
    // ==========================================

    processMenus();

    console.log(
        "[YT Smart Downloader] Initialized"
    );

})();
