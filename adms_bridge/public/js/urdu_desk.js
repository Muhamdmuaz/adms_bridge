// Users whose language is Urdu (ur): a clearer Urdu font and bigger, bolder text across the desk,
// and a larger Veneer Scan page. Other users are not touched.
(function () {
	if ((document.documentElement.getAttribute("lang") || "").toLowerCase() !== "ur") return;
	var head = document.head || document.getElementsByTagName("head")[0];
	var link = document.createElement("link");
	link.rel = "stylesheet";
	link.href = "https://fonts.googleapis.com/css2?family=Noto+Naskh+Arabic:wght@400;500;600;700&display=swap";
	head.appendChild(link);
	var style = document.createElement("style");
	style.id = "urdu-desk-style";
	style.textContent = [
		'html[lang="ur"] body {',
		'  font-family: "Noto Naskh Arabic", var(--font-stack, system-ui), sans-serif;',
		"  font-weight: 500; line-height: 1.75;",
		"  --text-tiny: 13px; --text-2xs: 13px; --text-xs: 14px; --text-sm: 15px; --text-base: 16px;",
		"  --text-md: 17px; --text-lg: 19px; --text-xl: 21px; --text-2xl: 24px; --text-3xl: 28px;",
		"}",
		'html[lang="ur"] body input, html[lang="ur"] body textarea, html[lang="ur"] body select, html[lang="ur"] body button {',
		'  font-family: inherit; font-size: 16px;',
		"}",
		/* the Veneer Scan page: everything about 20% bigger, still fitting the phone width */
		'html[lang="ur"] .vs-root { zoom: 1.2; font-weight: 600; }',
	].join("\n");
	head.appendChild(style);
})();
