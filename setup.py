from pathlib import Path

from setuptools import setup, find_packages
from setuptools.command.build_py import build_py


class BuildWebAssets(build_py):
    """Include the same form, examples and static assets served by the checkout."""
    def run(self):
        super().run()
        root = Path(__file__).resolve().parent
        target = Path(self.build_lib) / "stimulus_generator" / "web"
        self.mkpath(str(target))
        self.copy_file(str(root / "webpage.html"), str(target))
        self.copy_tree(str(root / "static"), str(target / "static"))
        self.copy_tree(str(root / "examples"), str(target / "examples"))


with open("README.md", "r", encoding="utf-8") as fh:
    long_description = fh.read()

with open("requirements.txt", "r", encoding="utf-8") as f:
    requirements = f.read().splitlines()

setup(
    name="stimulus-generator",
    version="1.0.0",
    author="Stimulus Generator Team",
    description="A tool for generating experiment stimuli using large language models",
    long_description=long_description,
    long_description_content_type="text/markdown",
    url="https://github.com/k860822369/Stimulus-Generator",
    packages=find_packages(),
    cmdclass={"build_py": BuildWebAssets},
    include_package_data=True,
    classifiers=[
        "Programming Language :: Python :: 3",
        "License :: OSI Approved :: Apache Software License",
        "Operating System :: OS Independent",
    ],
    python_requires=">=3.8",
    install_requires=requirements,
    extras_require={"mcp": ["mcp>=1.26,<2"]},
    entry_points={
        "console_scripts": [
            "stimulus-generator=stimulus_generator.cli:main",
        ],
    },
    package_data={
        "": ["static/*", "*.html"],
    },
)
