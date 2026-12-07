// Standalone regression: g++ -std=c++11 -Wall -Wextra -Werror
// test/dav_put_file_regression.cpp -o dav_put_file_regression
#include "../module/webdav/KDavPutFile.h"
#include <assert.h>
#include <string.h>
#include <fstream>
#include <iostream>
#ifdef _WIN32
#include <direct.h>
#else
#include <dirent.h>
#endif

static std::string readFile(const std::string& path) {
	std::ifstream input(path.c_str(), std::ios::binary);
	return std::string((std::istreambuf_iterator<char>(input)), std::istreambuf_iterator<char>());
}
static void seed(const std::string& path, const char* content) {
	FILE* file = fopen(path.c_str(), "wb");
	assert(file);
	assert(fwrite(content, 1, strlen(content), file) == strlen(content));
	assert(fclose(file) == 0);
}
int main() {
#ifdef _WIN32
	char root[MAX_PATH];
	assert(GetTempPathA(sizeof(root), root));
	char directory[MAX_PATH];
	assert(GetTempFileNameA(root, "dav", 0, directory));
	assert(DeleteFileA(directory));
	assert(CreateDirectoryA(directory, NULL));
	std::string dir = directory;
#else
	char directory[] = "/tmp/kangle-dav-put-XXXXXX";
	assert(mkdtemp(directory));
	std::string dir = directory;
#endif
	std::string target = dir + "/target", victim = dir + "/victim", fresh = dir + "/new";
	seed(target, "old");
	seed(victim, "victim");
	{
		KDavPutFile upload;
		assert(upload.open(target.c_str()));
		assert(upload.existedBefore());
		assert(upload.write("partial", 7) == 7);
		assert(readFile(target) == "old");
	} // Simulated disconnect/stream error: destructor must abort.
	assert(readFile(target) == "old");
	{
		KDavPutFile upload;
		assert(upload.open(fresh.c_str()));
		assert(!upload.existedBefore());
		assert(upload.write("partial", 7) == 7);
	}
	struct stat st;
	assert(stat(fresh.c_str(), &st) != 0);
#ifndef _WIN32
	assert(chmod(target.c_str(), 06754) == 0);
	// Old predictable symlink traps must remain untouched.
	std::string trap = target + ".kangle-put-" + std::to_string(getpid()) + "-0";
	assert(symlink(victim.c_str(), trap.c_str()) == 0);
#endif
	{
		KDavPutFile upload;
		assert(upload.open(target.c_str()));
		assert(upload.write("replacement", 11) == 11);
		assert(upload.commit());
		assert(!upload.commit());
	}
	assert(readFile(target) == "replacement");
	assert(readFile(victim) == "victim");
#ifndef _WIN32
	assert(stat(target.c_str(), &st) == 0 && (st.st_mode & 07777) == 0754);
	assert(unlink(trap.c_str()) == 0);
	std::string link = dir + "/link";
	assert(symlink(victim.c_str(), link.c_str()) == 0);
	{
		KDavPutFile upload;
		assert(!upload.open(link.c_str()));
	}
	assert(readFile(victim) == "victim");
	assert(unlink(link.c_str()) == 0);
	// Replacing the staging pathname cannot redirect descriptor-based chmod
	// or make commit publish a symlink. The victim must keep its mode/content.
	assert(chmod(victim.c_str(), 0600) == 0);
	{
		KDavPutFile upload;
		assert(upload.open(target.c_str()));
		assert(upload.write("new", 3) == 3);
		DIR* entries = opendir(dir.c_str());
		assert(entries);
		std::string staging;
		for (dirent* entry = readdir(entries); entry; entry = readdir(entries)) {
			if (std::string(entry->d_name).find("target.kangle-put-") == 0)
				staging = dir + "/" + entry->d_name;
		}
		closedir(entries);
		assert(!staging.empty());
		assert(unlink(staging.c_str()) == 0);
		assert(symlink(victim.c_str(), staging.c_str()) == 0);
		assert(!upload.commit());
	}
	assert(readFile(target) == "replacement");
	assert(readFile(victim) == "victim");
	assert(stat(victim.c_str(), &st) == 0 && (st.st_mode & 0777) == 0600);
#endif
	{
		KDavPutFile upload;
		assert(upload.open(fresh.c_str()));
		assert(upload.commit()); // Empty PUT is valid.
	}
	assert(readFile(fresh).empty());
#ifndef _WIN32
	assert(stat(fresh.c_str(), &st) == 0 && (st.st_mode & 0777) == 0600);
	// Parent path replacement cannot redirect either commit or abort cleanup.
	std::string anchor = dir + "/anchor", moved = dir + "/moved";
	assert(mkdir(anchor.c_str(), 0700) == 0);
	{
		KDavPutFile upload;
		assert(upload.open((anchor + "/file").c_str()));
		assert(upload.write("anchored", 8) == 8);
		assert(rename(anchor.c_str(), moved.c_str()) == 0);
		assert(mkdir(anchor.c_str(), 0700) == 0);
		seed(anchor + "/file", "unrelated");
		assert(upload.commit());
	}
	assert(readFile(moved + "/file") == "anchored");
	assert(readFile(anchor + "/file") == "unrelated");
	assert(remove((moved + "/file").c_str()) == 0);
	assert(remove((anchor + "/file").c_str()) == 0);
	assert(rmdir(moved.c_str()) == 0);
	assert(rmdir(anchor.c_str()) == 0);
#endif
	{
		KDavPutFile upload;
		assert(!upload.open(dir.c_str())); // Never replace a directory.
		assert(!upload.open((dir + "/missing/file").c_str()));
	}
	// Make rename fail after a complete body; neither target nor staging leaks.
	std::string blocked = dir + "/blocked";
	{
		KDavPutFile upload;
		assert(upload.open(blocked.c_str()));
		assert(upload.write("data", 4) == 4);
#ifdef _WIN32
		assert(CreateDirectoryA(blocked.c_str(), NULL));
#else
		assert(mkdir(blocked.c_str(), 0700) == 0);
#endif
		assert(!upload.commit());
	}
#ifdef _WIN32
	assert(RemoveDirectoryA(blocked.c_str()));
#else
	assert(rmdir(blocked.c_str()) == 0);
#endif
	assert(remove(target.c_str()) == 0);
	assert(remove(victim.c_str()) == 0);
	assert(remove(fresh.c_str()) == 0);
#ifdef _WIN32
	assert(RemoveDirectoryA(dir.c_str()));
#else
	// rmdir also verifies every aborted transaction cleaned its temporary file.
	assert(rmdir(dir.c_str()) == 0);
#endif
	std::cout << "DAV PUT file regression passed" << std::endl;
}
