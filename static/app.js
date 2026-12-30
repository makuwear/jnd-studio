(function () {
    "use strict";

    var reducedMotion = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

    // 1. Format YYYY-MM-DD dates as "12 Dec 2026"
    var months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
    document.querySelectorAll("[data-date]").forEach(function (el) {
        var raw = (el.getAttribute("data-date") || "").trim();
        var m = raw.match(/^(\d{4})-(\d{2})-(\d{2})/);
        if (m) {
            var mon = months[parseInt(m[2], 10) - 1] || m[2];
            el.textContent = parseInt(m[3], 10) + " " + mon + " " + m[1];
        }
    });

    // 2. Sidebar collapse (desktop) + mobile drawer
    var collapseBtn = document.getElementById("sidebarCollapseBtn");
    if (localStorage.getItem("jnd_sidebar_collapsed") === "1" && window.innerWidth > 768) {
        document.body.classList.add("sidebar-collapsed");
    }
    if (collapseBtn) {
        collapseBtn.addEventListener("click", function () {
            var collapsed = document.body.classList.toggle("sidebar-collapsed");
            localStorage.setItem("jnd_sidebar_collapsed", collapsed ? "1" : "0");
        });
    }

    var mobileMenuBtn = document.getElementById("mobileMenuBtn");
    var sidebar = document.getElementById("sidebar");
    var drawerBackdrop = document.getElementById("drawerBackdrop");
    function setDrawer(open) {
        if (!sidebar || !drawerBackdrop) return;
        sidebar.classList.toggle("open", open);
        drawerBackdrop.classList.toggle("open", open);
        if (mobileMenuBtn) mobileMenuBtn.setAttribute("aria-expanded", open ? "true" : "false");
    }
    if (mobileMenuBtn) {
        mobileMenuBtn.addEventListener("click", function () {
            setDrawer(!sidebar.classList.contains("open"));
        });
    }
    if (drawerBackdrop) {
        drawerBackdrop.addEventListener("click", function () { setDrawer(false); });
    }

    // 3. Mobile filter bottom sheet
    document.querySelectorAll("[data-filter-toggle]").forEach(function (btn) {
        btn.addEventListener("click", function () {
            var panel = document.getElementById(btn.getAttribute("data-filter-toggle"));
            if (panel) {
                var open = panel.classList.toggle("open");
                btn.setAttribute("aria-expanded", open ? "true" : "false");
            }
        });
    });

    // 4. Global client-side quick search
    var globalSearch = document.getElementById("globalSearchInput");
    if (globalSearch) {
        globalSearch.addEventListener("input", function () {
            var term = globalSearch.value.trim().toLowerCase();
            document.querySelectorAll("[data-searchable]").forEach(function (el) {
                var text = (el.getAttribute("data-searchable") || el.textContent || "").toLowerCase();
                el.classList.toggle("is-hidden", term !== "" && text.indexOf(term) === -1);
            });
        });
    }

    // 5. Grid / List segmented view toggle (saved in localStorage)
    var viewBtns = document.querySelectorAll("[data-view-btn]");
    var gridView = document.getElementById("designsGridView");
    var listView = document.getElementById("designsListView");
    function applyViewMode(mode) {
        if (!gridView || !listView) return;
        viewBtns.forEach(function (b) { b.classList.toggle("active", b.getAttribute("data-view-btn") === mode); });
        if (mode === "list") {
            gridView.classList.add("is-hidden");
            listView.classList.remove("is-hidden");
        } else {
            listView.classList.add("is-hidden");
            gridView.classList.remove("is-hidden");
        }
    }
    if (viewBtns.length && gridView && listView) {
        var savedMode = localStorage.getItem("jnd_view_mode") || "grid";
        applyViewMode(savedMode);
        viewBtns.forEach(function (btn) {
            btn.addEventListener("click", function () {
                var mode = btn.getAttribute("data-view-btn");
                localStorage.setItem("jnd_view_mode", mode);
                applyViewMode(mode);
            });
        });
    }

    // 6. Stats counter animation (< 500ms)
    if (!reducedMotion) {
        document.querySelectorAll("[data-countup]").forEach(function (el) {
            var target = parseFloat(el.getAttribute("data-countup"));
            var decimals = parseInt(el.getAttribute("data-decimals") || "0", 10);
            if (isNaN(target) || target === 0) return;
            var start = performance.now();
            var duration = 420;
            function step(now) {
                var p = Math.min(1, (now - start) / duration);
                var eased = 1 - Math.pow(1 - p, 3);
                var val = target * eased;
                el.textContent = decimals > 0 ? val.toFixed(decimals) : Math.round(val).toString();
                if (p < 1) requestAnimationFrame(step);
                else el.textContent = decimals > 0 ? target.toFixed(decimals) : target.toString();
            }
            requestAnimationFrame(step);
        });
    }

    // 7. Toasts auto-dismiss (5s, pause on hover)
    document.querySelectorAll("[data-toast]").forEach(function (toast) {
        var timer = null;
        function startTimer() {
            timer = setTimeout(function () { toast.remove(); }, 5000);
        }
        toast.addEventListener("mouseenter", function () { clearTimeout(timer); });
        toast.addEventListener("mouseleave", startTimer);
        startTimer();
    });

    // 8. Custom delete confirmation modal (falls back to native confirm if modal missing)
    var delModal = document.getElementById("deleteModal");
    var delTitle = document.getElementById("deleteModalTitle");
    var delBody = document.getElementById("deleteModalBody");
    var delCancel = document.getElementById("deleteModalCancel");
    var delConfirm = document.getElementById("deleteModalConfirm");
    var pendingDeleteForm = null;

    if (delModal && delConfirm && delCancel) {
        document.addEventListener("submit", function (e) {
            var form = e.target;
            if (form && form.matches("form[data-confirm-title]") && !form.dataset.confirmed) {
                e.preventDefault();
                pendingDeleteForm = form;
                delTitle.textContent = form.getAttribute("data-confirm-title");
                delBody.textContent = form.getAttribute("data-confirm-body") || "This cannot be undone.";
                delModal.classList.add("open");
                delCancel.focus();
            }
        });
        delCancel.addEventListener("click", function () {
            delModal.classList.remove("open");
            pendingDeleteForm = null;
        });
        delModal.addEventListener("click", function (e) {
            if (e.target === delModal) {
                delModal.classList.remove("open");
                pendingDeleteForm = null;
            }
        });
        delConfirm.addEventListener("click", function () {
            if (pendingDeleteForm) {
                pendingDeleteForm.dataset.confirmed = "1";
                pendingDeleteForm.submit();
            }
        });
    }

    // 9. File dropzone preview + filename + size
    document.querySelectorAll(".file-drop").forEach(function (drop) {
        var input = drop.querySelector('input[type="file"]');
        var meta = drop.querySelector(".file-drop-meta");
        var preview = drop.querySelector(".file-drop-preview");
        if (!input || !meta) return;

        input.addEventListener("change", function () {
            if (input.files && input.files.length) {
                var f = input.files[0];
                var size = f.size >= 1048576
                    ? (f.size / 1048576).toFixed(1) + " MB"
                    : Math.max(1, Math.round(f.size / 1024)) + " KB";
                meta.textContent = f.name + " · " + size;
                drop.classList.add("has-file");

                if (preview && f.type && f.type.indexOf("image/") === 0) {
                    var reader = new FileReader();
                    reader.onload = function (ev) {
                        preview.innerHTML = '<img src="' + ev.target.result + '" alt="Selected preview">';
                    };
                    reader.readAsDataURL(f);
                }
            }
        });
        drop.addEventListener("dragover", function (e) { e.preventDefault(); drop.classList.add("dragover"); });
        drop.addEventListener("dragleave", function () { drop.classList.remove("dragover"); });
        drop.addEventListener("drop", function (e) {
            e.preventDefault();
            drop.classList.remove("dragover");
            if (e.dataTransfer.files && e.dataTransfer.files.length) {
                input.files = e.dataTransfer.files;
                input.dispatchEvent(new Event("change"));
            }
        });
    });

    // 10. Form loading state
    document.querySelectorAll("form[data-loading]").forEach(function (form) {
        form.addEventListener("submit", function () {
            var label = form.getAttribute("data-loading") || "Saving…";
            form.querySelectorAll('button[type="submit"]').forEach(function (btn) {
                btn.disabled = true;
                if (!btn.name || document.activeElement === btn) {
                    btn.innerHTML = '<span class="spinner" aria-hidden="true"></span> ' + label;
                }
            });
        });
    });

    // 11. Remark live character counter (turns ruby at >= 450)
    document.querySelectorAll("[data-remark-input]").forEach(function (inp) {
        var counter = inp.parentElement.querySelector(".remark-counter");
        if (!counter) return;
        function update() {
            var len = inp.value.length;
            counter.textContent = len + " / 500";
            counter.classList.toggle("near-limit", len >= 450);
        }
        inp.addEventListener("input", update);
        update();
    });

    // 12. Clickable table rows
    document.querySelectorAll("tr[data-href]").forEach(function (row) {
        row.addEventListener("click", function (e) {
            if (e.target.closest("a, button, input, form")) return;
            window.location.href = row.getAttribute("data-href");
        });
    });

    // 13. Lightbox (with zoom + swipe + prev/next) & Shortcuts modal
    var lb = document.getElementById("lightbox");
    var lbImg = document.getElementById("lightboxImg");
    var lbPrev = document.getElementById("lbPrev");
    var lbNext = document.getElementById("lbNext");
    var lbClose = document.getElementById("lbClose");
    var lbList = [];
    var lbIndex = 0;

    function showLbAt(idx) {
        if (!lbList.length || !lbImg) return;
        lbIndex = (idx + lbList.length) % lbList.length;
        lbImg.src = lbList[lbIndex].getAttribute("data-fullsrc") || lbList[lbIndex].src;
        lbImg.alt = lbList[lbIndex].alt || "Design preview";
        lbImg.classList.remove("zoomed");
    }

    if (lbImg) {
        lbImg.addEventListener("click", function (e) {
            e.stopPropagation();
            lbImg.classList.toggle("zoomed");
        });
    }
    if (lbPrev) lbPrev.addEventListener("click", function (e) { e.stopPropagation(); showLbAt(lbIndex - 1); });
    if (lbNext) lbNext.addEventListener("click", function (e) { e.stopPropagation(); showLbAt(lbIndex + 1); });
    if (lbClose) lbClose.addEventListener("click", function (e) { e.stopPropagation(); lb.classList.remove("open"); });

    if (lb) {
        var touchX = 0;
        lb.addEventListener("touchstart", function (e) { touchX = e.changedTouches[0].clientX; }, { passive: true });
        lb.addEventListener("touchend", function (e) {
            var dx = e.changedTouches[0].clientX - touchX;
            if (Math.abs(dx) > 45) showLbAt(dx < 0 ? lbIndex + 1 : lbIndex - 1);
        }, { passive: true });
    }

    var shortcutsModal = document.getElementById("shortcutsModal");
    var shortcutsBtn = document.getElementById("shortcutsBtn");

    if (shortcutsBtn && shortcutsModal) {
        shortcutsBtn.addEventListener("click", function () { shortcutsModal.classList.add("open"); });
        shortcutsModal.addEventListener("click", function (e) {
            if (e.target === shortcutsModal) shortcutsModal.classList.remove("open");
        });
    }

    document.addEventListener("click", function (e) {
        var t = e.target;
        if (t && t.matches("[data-lightbox]")) {
            lbList = Array.prototype.slice.call(document.querySelectorAll("[data-lightbox]"));
            lbIndex = Math.max(0, lbList.indexOf(t));
            showLbAt(lbIndex);
            lb.classList.add("open");
        }
    });

    document.addEventListener("keydown", function (e) {
        var tag = (e.target && e.target.tagName) || "";
        var inInput = tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";

        if (e.key === "Escape") {
            if (lb) lb.classList.remove("open");
            if (delModal) delModal.classList.remove("open");
            if (shortcutsModal) shortcutsModal.classList.remove("open");
            setDrawer(false);
            return;
        }
        if (lb && lb.classList.contains("open")) {
            if (e.key === "ArrowRight") showLbAt(lbIndex + 1);
            if (e.key === "ArrowLeft") showLbAt(lbIndex - 1);
            return;
        }
        if (inInput) return;

        if (e.key === "/" && globalSearch) {
            e.preventDefault();
            globalSearch.focus();
        } else if (e.key === "?" && shortcutsModal) {
            e.preventDefault();
            shortcutsModal.classList.toggle("open");
        } else if (e.key === "n") {
            var addBtn = document.querySelector("[data-shortcut-new]");
            if (addBtn) window.location.href = addBtn.getAttribute("href");
        }
    });

    // 14. Optional voice hints (Web Speech API, zero cost)
    var voiceEnabled = localStorage.getItem("jnd_voice_hints") === "1";
    var voiceToggle = document.getElementById("voiceHintsBtn");
    function updateVoiceBtn() {
        if (voiceToggle) voiceToggle.textContent = voiceEnabled ? "🔊 Voice On" : "🔇 Voice";
    }
    updateVoiceBtn();
    if (voiceToggle) {
        voiceToggle.addEventListener("click", function () {
            voiceEnabled = !voiceEnabled;
            localStorage.setItem("jnd_voice_hints", voiceEnabled ? "1" : "0");
            updateVoiceBtn();
            if (voiceEnabled && window.speechSynthesis) {
                window.speechSynthesis.cancel();
                window.speechSynthesis.speak(new SpeechSynthesisUtterance("Voice hints enabled"));
            }
        });
    }
    document.addEventListener("click", function (e) {
        if (!voiceEnabled || !window.speechSynthesis) return;
        var el = e.target.closest("[data-voice]");
        if (el) {
            window.speechSynthesis.cancel();
            window.speechSynthesis.speak(new SpeechSynthesisUtterance(el.getAttribute("data-voice")));
        }
    });

    // 14. Password show/hide toggle
    document.querySelectorAll("[data-pw-toggle]").forEach(function (btn) {
        btn.addEventListener("click", function () {
            var inp = document.getElementById(btn.getAttribute("data-pw-toggle"));
            if (!inp) return;
            var show = inp.type === "password";
            inp.type = show ? "text" : "password";
            btn.textContent = show ? "Hide" : "Show";
        });
    });

    // Instant optimistic Add to Cart (zero page reload delay)
    document.addEventListener("submit", function (e) {
        var form = e.target;
        if (!form || !form.matches("form[action='/cart/add']")) return;
        e.preventDefault();
        var btn = form.querySelector("button[type='submit']");
        var tile = form.closest(".design-tile");
        var origText = btn ? btn.textContent : "";
        if (btn) {
            btn.textContent = "Added ✓";
            btn.disabled = true;
        }
        if (tile) {
            tile.classList.add("is-selected");
            var media = tile.querySelector(".tile-media");
            if (media && !media.querySelector(".added-chip")) {
                var chip = document.createElement("span");
                chip.className = "added-chip";
                chip.textContent = "In Cart ✓";
                media.insertBefore(chip, media.firstChild);
            }
        }
        fetch(form.action, {
            method: "POST",
            body: new FormData(form),
            headers: { "X-Requested-With": "fetch" },
            credentials: "same-origin"
        }).then(function (r) { return r.json(); }).then(function (res) {
            if (res && res.ok) {
                var cartBtn = document.querySelector(".public-cart-btn");
                if (cartBtn) {
                    cartBtn.innerHTML = '<svg class="icon icon-sm"><use href="#i-cart"/></svg> Cart (' + res.cart_count + ')';
                }
            }
            if (btn) {
                btn.textContent = "Add Again";
                btn.disabled = false;
            }
        }).catch(function () {
            if (btn) {
                btn.textContent = origText;
                btn.disabled = false;
            }
            form.submit();
        });
    });

    if ("serviceWorker" in navigator) {
        navigator.serviceWorker.register("/sw.js").catch(function () {});
    }

    // Smooth image reveal over skeleton shimmer
    document.querySelectorAll(".tile-media.is-loading img").forEach(function (img) {
        var box = img.closest(".tile-media");
        if (!box) return;
        function done() { box.classList.remove("is-loading"); }
        if (img.complete && img.naturalWidth > 0) {
            done();
        } else {
            img.addEventListener("load", done, { once: true });
            img.addEventListener("error", done, { once: true });
        }
    });

    // Show skeleton grid while navigating between categories/filters
    var skel = document.getElementById("storeSkeletonGrid");
    var grid = document.getElementById("catalog-grid");
    function showSkeleton() {
        if (skel && grid) {
            grid.hidden = true;
            skel.hidden = false;
        }
    }
    document.querySelectorAll("[data-skeleton-nav]").forEach(function (el) {
        el.addEventListener("click", showSkeleton);
    });
    document.querySelectorAll("[data-skeleton-form]").forEach(function (f) {
        f.addEventListener("submit", showSkeleton);
    });
})();
